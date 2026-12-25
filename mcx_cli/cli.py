#!/usr/bin/env python3
"""
mcx-cli: Interactive NXP MCUXpresso SDK project browser & exporter for Windows & WSL2/Linux.

Features:
  1. Discover SDKs in configured search paths (default D:\\NXP\\... on Windows, /mnt/d/NXP/... on WSL2) with versions
  2. Board selection with case-insensitive fuzzy search (auto-skip for single-board SDKs)
  3. Per-SDK SQLite index (<sdk_root>/.mcx_cli_index.db) built once in parallel -> instant lookup
  4. Single-session seamless curses TUI across all 6 steps (zero shell flickering)
  5. Export modes: repo / freestanding / standalone (in-place build & zero-copy flatten)
  6. Full CPU parallelization (-jN) + Windows MCUXpresso for VS Code compatibility + help.sh / help.bat
"""

import argparse
import csv
import hashlib
import json
import locale
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import curses
import yaml
from west.app.main import WestApp
from west.version import __version__ as WEST_VERSION

IS_WINDOWS = sys.platform == "win32"

DEFAULT_SDK_PATH = Path("D:/NXP/mcuxpresso-sdk") if IS_WINDOWS else Path("/mnt/d/NXP/mcuxpresso-sdk")
SDKS_ROOT_PATH = Path("D:/NXP/SDKS") if IS_WINDOWS else Path("/mnt/d/NXP/SDKS")
FALLBACK_CACHE_DIR = Path.home() / ".cache" / "mcx-cli"
CONFIG_DIR = Path.home() / ".mcx-cli"
CONFIG_FILE = CONFIG_DIR / "config.json"
INDEX_FILENAME = ".mcx_cli_index.db"
INDEX_SCHEMA_VERSION = "1"
DEFAULT_JOBS = 10
DEFAULT_THEME = "dark"
DEFAULT_EXAMPLE_DETAIL_LINES = 3
MIN_EXAMPLE_DETAIL_LINES = 1
MAX_EXAMPLE_DETAIL_LINES = 10
VALID_THEMES = ("dark", "auto", "light", "classic")
VALID_COLOR_KEYS = (
    "title",
    "selected_fg",
    "selected_bg",
    "selected_bold",
    "selected_reverse",
    "accent",
    "hint",
    "error",
)
VALID_COLOR_NAMES = (
    "default",
    "black",
    "red",
    "green",
    "yellow",
    "blue",
    "magenta",
    "cyan",
    "white",
)
THEME_PRESETS: Dict[str, Dict[str, object]] = {
    "dark": {
        "title": "cyan",
        "selected_fg": "white",
        "selected_bg": "blue",
        "selected_bold": True,
        "selected_reverse": False,
        "accent": "green",
        "hint": "yellow",
        "error": "red",
    },
    "auto": {
        "title": "cyan",
        "selected_fg": "default",
        "selected_bg": "default",
        "selected_bold": True,
        "selected_reverse": True,
        "accent": "green",
        "hint": "yellow",
        "error": "red",
    },
    "light": {
        "title": "blue",
        "selected_fg": "white",
        "selected_bg": "blue",
        "selected_bold": True,
        "selected_reverse": False,
        "accent": "green",
        "hint": "magenta",
        "error": "red",
    },
    "classic": {
        "title": "cyan",
        "selected_fg": "black",
        "selected_bg": "cyan",
        "selected_bold": False,
        "selected_reverse": False,
        "accent": "green",
        "hint": "yellow",
        "error": "red",
    },
}

DEFAULT_TOOLCHAIN_CANDIDATES = [
    Path.home() / "opt" / "arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi",
    Path.home() / "toolchains" / "arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi",
]
DEFAULT_RUBY_BIN_CANDIDATES = (
    [
        Path("C:/Ruby32-x64/bin"),
        Path("C:/Ruby33-x64/bin"),
        Path("C:/Ruby31-x64/bin"),
    ]
    if IS_WINDOWS
    else [Path.home() / "opt" / "ruby-3.2.6" / "bin"]
)
DEFAULT_LOCAL_BIN = Path.home() / ".local" / "bin"


@dataclass
class SdkInfo:
    name: str
    path: Path
    mcuxsdk_dir: Optional[Path]
    version: str
    is_default: bool
    is_legacy: bool
    board_count: int
    boards: List[str]


@dataclass
class ExampleInfo:
    name: str
    rel_path: str
    category: str
    brief: str
    core_id: str
    board_key: str
    has_sysbuild: bool


@dataclass
class AppConfig:
    sdk_search_paths: List[Path]
    default_sdk: Optional[Path] = None
    default_jobs: int = DEFAULT_JOBS
    theme: str = DEFAULT_THEME
    colors: Dict[str, str] = field(default_factory=dict)
    example_detail_lines: int = DEFAULT_EXAMPLE_DETAIL_LINES
    jlink_path: Optional[Path] = None
    from_file: bool = False


@dataclass
class ExportPlan:
    sdk: SdkInfo
    board: str
    example: ExampleInfo
    export_type: str
    out_dir: Path
    jobs: int = DEFAULT_JOBS


# ---------------------------------------------------------------------------
# Display width helpers (safe UTF-8 / CJK truncation for curses)
# ---------------------------------------------------------------------------

def char_display_width(ch: str) -> int:
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def str_display_width(text: str) -> int:
    return sum(char_display_width(c) for c in text)


def truncate_to_width(text: str, max_width: int) -> str:
    if max_width <= 0:
        return ""
    width = 0
    out: List[str] = []
    for ch in text:
        w = char_display_width(ch)
        if width + w > max_width:
            if max_width >= 3 and width >= 2:
                while out and width + 3 > max_width:
                    removed = out.pop()
                    width -= char_display_width(removed)
                out.append("...")
            break
        out.append(ch)
        width += w
    return "".join(out)


def _wrap_single_line(
    line: str,
    max_width: int,
    max_lines: Optional[int] = None,
    ellipsis_on_truncate: bool = False,
) -> List[str]:
    """Wrap a single line of text to max_width columns."""
    if not line or max_width <= 0 or (max_lines is not None and max_lines <= 0):
        return []

    lines: List[str] = []
    pos = 0
    n = len(line)
    while pos < n and (max_lines is None or len(lines) < max_lines):
        if lines:
            while pos < n and line[pos] == " ":
                pos += 1
            if pos >= n:
                break

        if ellipsis_on_truncate and max_lines is not None and len(lines) == max_lines - 1:
            lines.append(truncate_to_width(line[pos:], max_width))
            break

        width = 0
        end = pos
        last_space = -1
        while end < n:
            ch = line[end]
            cw = char_display_width(ch)
            if width + cw > max_width:
                break
            if ch == " ":
                last_space = end
            width += cw
            end += 1

        if end == n:
            lines.append(line[pos:])
            break

        if last_space > pos:
            lines.append(line[pos:last_space])
            pos = last_space + 1
        elif end > pos:
            lines.append(line[pos:end])
            pos = end
        else:
            lines.append(line[pos : pos + 1])
            pos += 1
    return lines


def _wrap_text_to_width(text: str, max_width: int, max_lines: int) -> List[str]:
    """Wrap text to fit within max_width columns across at most max_lines lines."""
    cleaned = " ".join(text.split())
    return _wrap_single_line(cleaned, max_width, max_lines=max_lines, ellipsis_on_truncate=True)


def _wrap_paragraph_lines(text: str, max_width: int) -> List[str]:
    """Wrap multi-line text to max_width columns without truncation, preserving blank lines."""
    if not text or max_width <= 0:
        return []
    out: List[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.rstrip()
        if not stripped:
            out.append("")
        else:
            out.extend(_wrap_single_line(stripped, max_width))
    return out


def pad_to_width(text: str, target_width: int) -> str:
    """Truncate or right-pad text using CJK display width instead of str len."""
    if target_width <= 0:
        return ""
    clipped = truncate_to_width(text, target_width)
    pad = max(0, target_width - str_display_width(clipped))
    return clipped + (" " * pad)


def clear_screen(stdscr) -> None:
    """Clear curses screen; force full redraw on Windows PDCurses to prevent wide-char ghosts."""
    if IS_WINDOWS:
        stdscr.clear()
    else:
        stdscr.erase()


def _prepare_addstr_text(text: str, avail: int) -> str:
    """Clip text to avail display columns and compensate for PDCurses wide-char length bias on Windows."""
    clipped = truncate_to_width(text.replace("\n", " ").replace("\r", ""), avail)
    if IS_WINDOWS:
        wide_extra = str_display_width(clipped) - len(clipped)
        if wide_extra > 0:
            pad = min(wide_extra, max(0, avail - len(clipped)))
            clipped += " " * pad
    return clipped


def safe_addstr(stdscr, y: int, x: int, text: str, attr: int = 0) -> None:
    max_y, max_x = stdscr.getmaxyx()
    if y < 0 or y >= max_y or x < 0 or x >= max_x:
        return
    avail = max_x - x - 1
    if avail <= 0:
        return
    out = _prepare_addstr_text(text, avail)
    try:
        stdscr.addstr(y, x, out, attr)
    except curses.error:
        pass


# ---------------------------------------------------------------------------
# Toolchain, Ruby, Ninja & SDK discovery
# ---------------------------------------------------------------------------

def detect_armgcc_dir() -> Optional[Path]:
    gcc_exe = "arm-none-eabi-gcc.exe" if IS_WINDOWS else "arm-none-eabi-gcc"
    env_dir = os.environ.get("ARMGCC_DIR", "").strip()
    if env_dir:
        p = Path(env_dir).expanduser()
        if (p / "bin" / gcc_exe).is_file():
            return p

    candidates: List[Path] = []
    if IS_WINDOWS:
        mcux_tools = Path.home() / ".mcuxpressotools"
        if mcux_tools.is_dir():
            try:
                candidates.extend(sorted(mcux_tools.glob("arm-gnu-toolchain-*"), reverse=True))
            except OSError:
                pass
    candidates.extend(DEFAULT_TOOLCHAIN_CANDIDATES)

    for cand in candidates:
        if (cand / "bin" / gcc_exe).is_file():
            return cand
    gcc_in_path = shutil.which("arm-none-eabi-gcc")
    if gcc_in_path:
        return Path(gcc_in_path).resolve().parent.parent
    return None


def detect_preferred_ruby_bin() -> Optional[Path]:
    ruby_exe = "ruby.exe" if IS_WINDOWS else "ruby"
    candidates: List[Path] = []
    if IS_WINDOWS:
        mcux_tools = Path.home() / ".mcuxpressotools"
        if mcux_tools.is_dir():
            try:
                for p in sorted(mcux_tools.glob("ruby*"), reverse=True):
                    candidates.append(p / "bin")
            except OSError:
                pass
    candidates.extend(DEFAULT_RUBY_BIN_CANDIDATES)

    for cand in candidates:
        if (cand / ruby_exe).is_file():
            return cand
    ruby_in_path = shutil.which("ruby")
    if ruby_in_path:
        return Path(ruby_in_path).resolve().parent
    return None


def build_tool_env(jobs: int = DEFAULT_JOBS) -> Dict[str, str]:
    env = os.environ.copy()
    prepend_dirs: List[str] = []

    armgcc = detect_armgcc_dir()
    if armgcc:
        env["ARMGCC_DIR"] = str(armgcc)
        if str(armgcc) not in ("/usr", "/"):
            prepend_dirs.append(str(armgcc / "bin"))

    ruby_bin = detect_preferred_ruby_bin()
    if ruby_bin and str(ruby_bin) not in ("/usr/bin", "/bin"):
        prepend_dirs.append(str(ruby_bin))

    # Keep current Python 3.10+ (and pyenv shims) ahead of ~/.local/bin to avoid stale scripts
    py_bin_dir = str(Path(sys.executable).resolve().parent)
    if py_bin_dir not in ("/usr/bin", "/bin"):
        prepend_dirs.append(py_bin_dir)

    if IS_WINDOWS:
        mcux_tools = Path.home() / ".mcuxpressotools"
        if mcux_tools.is_dir():
            for tool_dir in (mcux_tools / "ninja", mcux_tools / "cmake" / "bin"):
                if tool_dir.is_dir():
                    prepend_dirs.append(str(tool_dir))
            try:
                for cand in sorted(mcux_tools.glob("cmake*"), reverse=True):
                    if (cand / "bin").is_dir():
                        prepend_dirs.append(str(cand / "bin"))
            except OSError:
                pass
    else:
        pyenv_shims = Path.home() / ".pyenv" / "shims"
        if pyenv_shims.is_dir():
            prepend_dirs.append(str(pyenv_shims))
        if DEFAULT_LOCAL_BIN.is_dir():
            prepend_dirs.append(str(DEFAULT_LOCAL_BIN))

    old_parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    merged: List[str] = []
    for p in prepend_dirs + old_parts:
        if p not in merged:
            merged.append(p)
    env["PATH"] = os.pathsep.join(merged)
    env["CMAKE_BUILD_PARALLEL_LEVEL"] = str(max(1, jobs))
    return env


def parse_mcux_version(sdk_root: Path) -> Tuple[str, Optional[Path], bool]:
    """Return (version_str, mcuxsdk_dir, is_legacy)."""
    mcuxsdk_dir = sdk_root / "mcuxsdk"
    if mcuxsdk_dir.is_dir():
        ver_file = mcuxsdk_dir / "MCUX_VERSION"
        if ver_file.is_file():
            kv: Dict[str, str] = {}
            try:
                for line in ver_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                    m = re.match(r"^\s*([A-Za-z0-9_]+)\s*=\s*(.+?)\s*$", line)
                    if m:
                        kv[m.group(1)] = m.group(2)
                year = kv.get("CURRENT_YEAR", "").zfill(2)
                major = kv.get("VERSION_MAJOR", "").zfill(2)
                minor = kv.get("VERSION_MINOR", "").zfill(2)
                if year and major:
                    ver = f"v{year}.{major}.{minor}" if minor else f"v{year}.{major}.00"
                    return ver, mcuxsdk_dir, False
            except OSError:
                pass
        return "v2x.xx (MCUX_VERSION missing)", mcuxsdk_dir, False

    for xml_file in sdk_root.glob("*_manifest_*.xml"):
        m = re.search(r"manifest_v?([0-9_]+)", xml_file.stem)
        ver_hint = m.group(1).replace("_", ".") if m else "2.x"
        return f"Legacy SDK (manifest v{ver_hint}, 不支持 west)", None, True
    if (sdk_root / "boards").is_dir() and (sdk_root / "devices").is_dir():
        return "Legacy SDK v2.x (不支持 west)", None, True
    return "未知格式", None, True


def list_boards_in_sdk(mcuxsdk_dir: Optional[Path]) -> List[str]:
    if not mcuxsdk_dir:
        return []
    boards_dir = mcuxsdk_dir / "examples" / "_boards"
    if not boards_dir.is_dir():
        return []
    boards: List[str] = []
    try:
        for entry in boards_dir.iterdir():
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            if (entry / "Kconfig").is_file() or (entry / "CMakeLists.txt").is_file() or (entry / "IDE.yml").is_file():
                boards.append(entry.name)
    except OSError:
        return []
    return sorted(boards, key=str.lower)


def normalize_user_path(raw: str) -> Path:
    """Normalize Linux/WSL or Windows path according to host OS."""
    s = raw.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        s = s[1:-1].strip()
    if IS_WINDOWS:
        m_wsl = re.match(r"^/mnt/([a-zA-Z])(?:/(.*))?$", s)
        if m_wsl:
            drive = m_wsl.group(1).upper()
            rest = (m_wsl.group(2) or "").strip("/")
            return Path(f"{drive}:/{rest}") if rest else Path(f"{drive}:/")
        return Path(s).expanduser()
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", s)
    if m:
        drive = m.group(1).lower()
        rest = m.group(2).replace("\\", "/").strip("/")
        return Path(f"/mnt/{drive}/{rest}") if rest else Path(f"/mnt/{drive}")
    return Path(s).expanduser()


def load_config() -> AppConfig:
    """Load persisted config from ~/.mcx-cli/config.json, falling back to built-in defaults."""
    default_paths = [DEFAULT_SDK_PATH, SDKS_ROOT_PATH]
    if not CONFIG_FILE.is_file():
        return AppConfig(
            sdk_search_paths=default_paths,
            default_sdk=DEFAULT_SDK_PATH,
            default_jobs=DEFAULT_JOBS,
            from_file=False,
        )

    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("config root must be a JSON object")

        raw_paths = data.get("sdk_search_paths", [])
        parsed_paths: List[Path] = []
        seen = set()
        if isinstance(raw_paths, list):
            for item in raw_paths:
                if not isinstance(item, str) or not item.strip():
                    continue
                p = normalize_user_path(item)
                key = str(p)
                if key not in seen:
                    seen.add(key)
                    parsed_paths.append(p)
        if not parsed_paths:
            parsed_paths = default_paths

        raw_def = data.get("default_sdk")
        default_sdk = normalize_user_path(raw_def) if isinstance(raw_def, str) and raw_def.strip() else None

        raw_jlink = data.get("jlink_path")
        jlink_path = normalize_user_path(raw_jlink) if isinstance(raw_jlink, str) and raw_jlink.strip() else None

        raw_jobs = data.get("default_jobs", DEFAULT_JOBS)
        default_jobs = int(raw_jobs) if isinstance(raw_jobs, (int, str)) and int(raw_jobs) >= 1 else DEFAULT_JOBS

        raw_theme = data.get("theme", DEFAULT_THEME)
        theme = raw_theme.strip().lower() if isinstance(raw_theme, str) and raw_theme.strip().lower() in VALID_THEMES else DEFAULT_THEME

        example_detail_lines = DEFAULT_EXAMPLE_DETAIL_LINES
        raw_detail_lines = data.get("example_detail_lines", DEFAULT_EXAMPLE_DETAIL_LINES)
        if not isinstance(raw_detail_lines, bool):
            try:
                parsed_detail_lines = int(raw_detail_lines)
                if MIN_EXAMPLE_DETAIL_LINES <= parsed_detail_lines <= MAX_EXAMPLE_DETAIL_LINES:
                    example_detail_lines = parsed_detail_lines
            except (ValueError, TypeError):
                pass

        parsed_colors: Dict[str, str] = {}
        raw_colors = data.get("colors")
        if isinstance(raw_colors, dict):
            for k, v in raw_colors.items():
                if k not in VALID_COLOR_KEYS:
                    continue
                if isinstance(v, bool):
                    parsed_colors[k] = "true" if v else "false"
                elif isinstance(v, str) and v.strip():
                    parsed_colors[k] = v.strip().lower()

        return AppConfig(
            sdk_search_paths=parsed_paths,
            default_sdk=default_sdk,
            default_jobs=default_jobs,
            theme=theme,
            colors=parsed_colors,
            example_detail_lines=example_detail_lines,
            jlink_path=jlink_path,
            from_file=True,
        )
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        print(f"[警告] 读取配置文件失败 ({CONFIG_FILE}): {exc}，将使用内置默认路径。", file=sys.stderr)
        return AppConfig(
            sdk_search_paths=default_paths,
            default_sdk=DEFAULT_SDK_PATH,
            default_jobs=DEFAULT_JOBS,
            from_file=False,
        )


def save_config(cfg: AppConfig) -> Path:
    """Persist AppConfig to ~/.mcx-cli/config.json."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "sdk_search_paths": [str(p) for p in cfg.sdk_search_paths],
        "default_sdk": str(cfg.default_sdk) if cfg.default_sdk else None,
        "default_jobs": max(1, cfg.default_jobs),
        "theme": cfg.theme if cfg.theme in VALID_THEMES else DEFAULT_THEME,
        "example_detail_lines": min(
            MAX_EXAMPLE_DETAIL_LINES,
            max(MIN_EXAMPLE_DETAIL_LINES, int(cfg.example_detail_lines)),
        ),
        "jlink_path": str(cfg.jlink_path) if cfg.jlink_path else None,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    if cfg.colors:
        payload["colors"] = dict(cfg.colors)
    CONFIG_FILE.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return CONFIG_FILE


def _is_sdk_dir(p: Path) -> bool:
    if not p.is_dir():
        return False
    if (p / "mcuxsdk").is_dir():
        return True
    try:
        if any(p.glob("*_manifest_*.xml")):
            return True
    except OSError:
        pass
    return (p / "boards").is_dir() and (p / "devices").is_dir()


def discover_sdks(cfg: Optional[AppConfig] = None) -> List[SdkInfo]:
    cfg = cfg or load_config()
    candidates: List[Path] = []
    seen = set()

    def _add_candidate(p: Path) -> None:
        try:
            resolved = str(p.resolve())
        except OSError:
            resolved = str(p)
        if resolved not in seen:
            seen.add(resolved)
            candidates.append(p)

    for root in cfg.sdk_search_paths:
        if not root.is_dir():
            continue
        if _is_sdk_dir(root):
            _add_candidate(root)
            continue
        try:
            level1 = sorted(
                [p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")],
                key=lambda p: p.name.lower(),
            )
        except OSError:
            continue
        for c in level1:
            if _is_sdk_dir(c):
                _add_candidate(c)
                continue
            try:
                level2 = sorted(
                    [gc for gc in c.iterdir() if gc.is_dir() and not gc.name.startswith(".")],
                    key=lambda gc: gc.name.lower(),
                )
            except OSError:
                continue
            for gc in level2:
                if _is_sdk_dir(gc):
                    _add_candidate(gc)

    sdks: List[SdkInfo] = []
    for path in candidates:
        ver, mcuxsdk_dir, is_legacy = parse_mcux_version(path)
        if is_legacy or mcuxsdk_dir is None:
            continue
        boards = list_boards_in_sdk(mcuxsdk_dir)
        if not boards:
            continue
        sdks.append(
            SdkInfo(
                name=path.name,
                path=path,
                mcuxsdk_dir=mcuxsdk_dir,
                version=ver,
                is_default=False,
                is_legacy=is_legacy,
                board_count=len(boards),
                boards=boards,
            )
        )

    if not sdks:
        return sdks

    def _resolve_key(p: Optional[Path]) -> str:
        if p is None:
            return ""
        try:
            return str(p.resolve())
        except OSError:
            return str(p)

    default_idx: Optional[int] = None
    cfg_def_key = _resolve_key(cfg.default_sdk)
    if cfg_def_key:
        for i, s in enumerate(sdks):
            if _resolve_key(s.path) == cfg_def_key:
                default_idx = i
                break

    if default_idx is None:
        builtin_def_key = _resolve_key(DEFAULT_SDK_PATH)
        for i, s in enumerate(sdks):
            if _resolve_key(s.path) == builtin_def_key:
                default_idx = i
                break

    if default_idx is None:
        for i, s in enumerate(sdks):
            if not s.is_legacy:
                default_idx = i
                break

    if default_idx is not None:
        default_sdk = sdks[default_idx]
        default_sdk.is_default = True
        others = [s for i, s in enumerate(sdks) if i != default_idx]
        others.sort(key=lambda s: s.name.lower())
        return [default_sdk] + others

    sdks.sort(key=lambda s: s.name.lower())
    return sdks


# ---------------------------------------------------------------------------
# Per-SDK SQLite example indexing (fast parallel scan once per SDK)
# ---------------------------------------------------------------------------

def _sdk_index_db_path(sdk: SdkInfo) -> Path:
    """Prefer storing SQLite index in SDK root (<sdk>/.mcx_cli_index.db), fallback to ~/.cache/mcx-cli."""
    primary = sdk.path / INDEX_FILENAME
    if primary.is_file():
        return primary
    if os.access(sdk.path, os.W_OK):
        return primary
    FALLBACK_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = hashlib.md5(str(sdk.path.resolve()).encode("utf-8")).hexdigest()[:12]
    return FALLBACK_CACHE_DIR / f"index_{sdk.name}_{key}.db"


def _existing_db_path(sdk: SdkInfo) -> Optional[Path]:
    primary = sdk.path / INDEX_FILENAME
    if primary.is_file():
        return primary
    key = hashlib.md5(str(sdk.path.resolve()).encode("utf-8")).hexdigest()[:12]
    fb = FALLBACK_CACHE_DIR / f"index_{sdk.name}_{key}.db"
    if fb.is_file():
        return fb
    return None


def _examples_dir_mtime(mcuxsdk_dir: Path) -> float:
    ex_dir = mcuxsdk_dir / "examples"
    try:
        return ex_dir.stat().st_mtime
    except OSError:
        return 0.0


def _armgcc_explicitly_disabled(board_cfg) -> bool:
    if not isinstance(board_cfg, list):
        return False
    items = {str(x).strip() for x in board_cfg}
    has_dis_dbg = "-armgcc@debug" in items
    has_dis_rel = "-armgcc@release" in items
    has_en = any(x.startswith("+armgcc") for x in items)
    return has_dis_dbg and has_dis_rel and not has_en


def _parse_all_boards_from_yml(yml_path: Path, mcuxsdk_dir: Path) -> List[Tuple[str, str, str, str, str, str, str, int]]:
    """
    Parse one example.yml and return rows for ALL boards defined in it:
    (board, name, core_id, rel_path, category, brief, board_key, has_sysbuild)
    """
    try:
        content = yml_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []

    rel_path = yml_path.parent.relative_to(mcuxsdk_dir).as_posix()
    has_sysbuild = 1 if (yml_path.parent / "sysbuild.cmake").is_file() else 0
    rows: List[Tuple[str, str, str, str, str, str, str, int]] = []

    parsed = None
    try:
        parsed = yaml.safe_load(content)
    except Exception:
        parsed = None

    if isinstance(parsed, dict):
        for top_key, body in parsed.items():
            if not isinstance(body, dict):
                continue
            boards_map = body.get("boards")
            if not isinstance(boards_map, dict):
                continue
            contents = body.get("contents") or {}
            doc = contents.get("document") or {}
            raw_name = str(doc.get("name") or top_key)
            category = str(doc.get("category") or "")
            brief = str(doc.get("brief") or "").strip()

            for bkey, bcfg in boards_map.items():
                bkey_str = str(bkey).strip()
                if "@" in bkey_str:
                    board_name, core_id = bkey_str.split("@", 1)
                else:
                    board_name, core_id = bkey_str, ""
                if not board_name or _armgcc_explicitly_disabled(bcfg):
                    continue
                resolved_name = raw_name.replace(
                    "${core_id_suffix_name}", f"_{core_id}" if core_id else ""
                )
                if not resolved_name:
                    resolved_name = yml_path.parent.name
                rows.append((board_name, resolved_name, core_id, rel_path, category, brief, bkey_str, has_sysbuild))
        return rows

    # Regex fallback if YAML parser failed
    name_m = re.search(r"^\s+name:\s*(.+)$", content, re.MULTILINE)
    cat_m = re.search(r"^\s+category:\s*(.+)$", content, re.MULTILINE)
    brief_m = re.search(r"^\s+brief:\s*(.+)$", content, re.MULTILINE)
    raw_name = name_m.group(1).strip() if name_m else yml_path.parent.name
    category = cat_m.group(1).strip() if cat_m else ""
    brief = brief_m.group(1).strip() if brief_m else ""
    in_boards = False
    for line in content.splitlines():
        if re.match(r"^\s{2}boards:\s*$", line):
            in_boards = True
            continue
        if in_boards:
            if re.match(r"^\S", line) or re.match(r"^\s{2}[A-Za-z0-9_-]+:", line):
                break
            bm = re.match(r"^\s{4}([A-Za-z0-9_.-]+(?:@[A-Za-z0-9_]+)?)\s*:", line)
            if bm:
                bkey_str = bm.group(1)
                if "@" in bkey_str:
                    board_name, core_id = bkey_str.split("@", 1)
                else:
                    board_name, core_id = bkey_str, ""
                resolved_name = raw_name.replace(
                    "${core_id_suffix_name}", f"_{core_id}" if core_id else ""
                )
                rows.append((board_name, resolved_name, core_id, rel_path, category, brief, bkey_str, has_sysbuild))
    return rows


def _query_examples_from_sqlite(db_path: Path, board: str, expected_mtime: float) -> Optional[List[ExampleInfo]]:
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        cur = conn.cursor()
        meta = dict(cur.execute("SELECT key, value FROM meta").fetchall())
        if meta.get("schema_version") != INDEX_SCHEMA_VERSION:
            conn.close()
            return None
        db_mtime = float(meta.get("examples_mtime", -1))
        if abs(db_mtime - expected_mtime) > 1e-3:
            conn.close()
            return None
        rows = cur.execute(
            """
            SELECT name, rel_path, category, brief, core_id, board_key, has_sysbuild
            FROM examples
            WHERE board = ?
            ORDER BY lower(name), lower(core_id), lower(rel_path)
            """,
            (board,),
        ).fetchall()
        conn.close()
        return [
            ExampleInfo(
                name=r[0],
                rel_path=r[1],
                category=r[2],
                brief=r[3],
                core_id=r[4],
                board_key=r[5],
                has_sysbuild=bool(r[6]),
            )
            for r in rows
        ]
    except Exception:
        return None


def build_sdk_sqlite_index(
    sdk: SdkInfo,
    progress_cb=None,
) -> Path:
    assert sdk.mcuxsdk_dir is not None
    examples_root = sdk.mcuxsdk_dir / "examples"
    ex_mtime = _examples_dir_mtime(sdk.mcuxsdk_dir)

    yml_files: List[Path] = []
    for root, dirs, files in os.walk(examples_root):
        dirs[:] = [d for d in dirs if d not in ("_boards", "_common") and not d.startswith(".")]
        if "example.yml" in files:
            yml_files.append(Path(root) / "example.yml")
    yml_files.sort()

    total = len(yml_files)
    all_rows: List[Tuple[str, str, str, str, str, str, str, int]] = []
    workers = min(16, max(4, (os.cpu_count() or 4) * 2))

    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_parse_all_boards_from_yml, p, sdk.mcuxsdk_dir) for p in yml_files]
        for fut in as_completed(futures):
            done += 1
            res_rows = fut.result()
            if res_rows:
                all_rows.extend(res_rows)
            if progress_cb and (done == 1 or done % 30 == 0 or done == total):
                progress_cb(done, total, len(all_rows))

    db_path = _sdk_index_db_path(sdk)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = db_path.with_suffix(".db.tmp")
    if tmp_path.exists():
        tmp_path.unlink()

    conn = sqlite3.connect(str(tmp_path))
    try:
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute(
            """
            CREATE TABLE examples (
                board TEXT NOT NULL,
                name TEXT NOT NULL,
                core_id TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                category TEXT NOT NULL,
                brief TEXT NOT NULL,
                board_key TEXT NOT NULL,
                has_sysbuild INTEGER NOT NULL
            )
            """
        )
        conn.executemany(
            "INSERT INTO examples (board, name, core_id, rel_path, category, brief, board_key, has_sysbuild) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            all_rows,
        )
        conn.execute("CREATE INDEX idx_examples_board ON examples(board)")
        meta_rows = [
            ("schema_version", INDEX_SCHEMA_VERSION),
            ("sdk_path", str(sdk.path)),
            ("examples_mtime", repr(ex_mtime)),
            ("generated_at", datetime.now().isoformat()),
            ("total_files", str(total)),
            ("total_entries", str(len(all_rows))),
        ]
        conn.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", meta_rows)
        conn.commit()
    finally:
        conn.close()

    os.replace(tmp_path, db_path)
    return db_path


def scan_examples_for_board(
    sdk: SdkInfo,
    board: str,
    force_refresh: bool = False,
    progress_cb=None,
) -> List[ExampleInfo]:
    if not sdk.mcuxsdk_dir:
        return []
    ex_mtime = _examples_dir_mtime(sdk.mcuxsdk_dir)

    if not force_refresh:
        existing = _existing_db_path(sdk)
        if existing:
            cached = _query_examples_from_sqlite(existing, board, ex_mtime)
            if cached is not None:
                return cached

    db_path = build_sdk_sqlite_index(sdk, progress_cb=progress_cb)
    loaded = _query_examples_from_sqlite(db_path, board, ex_mtime)
    return loaded if loaded is not None else []


# ---------------------------------------------------------------------------
# Case-insensitive fuzzy search
# ---------------------------------------------------------------------------

def fuzzy_score(query: str, text: str) -> Optional[int]:
    """
    Case-insensitive contiguous substring matcher:
      1. Exact match
      2. Prefix match
      3. Contiguous substring match (e.g. 'nbu'/'NBU'/'Nbu' -> 'xx_nbu_yy', never 'xx_bu_y')
      4. Space-separated multi-token AND contiguous substring match
    """
    q = query.strip().lower()
    if not q:
        return 0
    t = text.lower()
    if q == t:
        return 10000
    if t.startswith(q):
        return 9000 - len(t)
    pos = t.find(q)
    if pos >= 0:
        boundary_bonus = 200 if (pos == 0 or t[pos - 1] in "_-/ ") else 0
        return 7000 + boundary_bonus - pos * 5 - len(t)

    tokens = [tok for tok in q.split() if tok]
    if len(tokens) <= 1:
        return None

    total_score = 5000
    for tok in tokens:
        p = t.find(tok)
        if p < 0:
            return None
        total_score -= p * 2
    return total_score - len(t)


def filter_items(items, query: str, text_fn):
    if not query.strip():
        return list(items)
    scored = []
    for item in items:
        s = fuzzy_score(query, text_fn(item))
        if s is not None:
            scored.append((s, item))
    scored.sort(key=lambda pair: (-pair[0], text_fn(pair[1]).lower()))
    return [pair[1] for pair in scored]


# ---------------------------------------------------------------------------
# Single-session seamless Curses TUI (Steps 1 to 6 without leaving curses)
# ---------------------------------------------------------------------------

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


THEME_DESCRIPTIONS: Dict[str, str] = {
    "dark": "深色终端高对比度 (白字蓝底选中，默认推荐)",
    "auto": "深浅色终端通用反色 (A_REVERSE 自适应反显)",
    "light": "浅色/白色背景终端 (深蓝标题 + 白字蓝底选中)",
    "classic": "经典青色风格 (黑字青底，去除粗体避免发灰)",
}


def _enable_win_ansi() -> None:
    """Best-effort enable ANSI escape processing on Windows consoles."""
    if not IS_WINDOWS or not sys.stdout.isatty():
        return
    try:
        import ctypes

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
    ex_mtime = _examples_dir_mtime(sdk.mcuxsdk_dir)
    if not force_refresh:
        existing = _existing_db_path(sdk)
        if existing:
            cached = _query_examples_from_sqlite(existing, board, ex_mtime)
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
    loaded = _query_examples_from_sqlite(db_path, board, ex_mtime)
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


EXPORT_TYPE_SUFFIX = {
    "repo": "rp",
    "freestanding": "fs",
    "standalone": "sta",
}


def default_export_dir(board: str, ex: ExampleInfo, export_type: str = "") -> Path:
    suffix = EXPORT_TYPE_SUFFIX.get(export_type, export_type)
    dir_name = f"{board}_{ex.name}_{suffix}" if suffix else f"{board}_{ex.name}"
    return Path.cwd() / dir_name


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


def tui_confirm_summary(
    stdscr,
    sdk: SdkInfo,
    board: str,
    ex: ExampleInfo,
    export_type: str,
    out_dir: Path,
    jobs: int = DEFAULT_JOBS,
) -> str:
    """In-TUI final confirmation panel (Step 6/6)."""
    curses.curs_set(0)
    armgcc = detect_armgcc_dir()
    ruby_bin = detect_preferred_ruby_bin()
    ninja_bin = shutil.which("ninja", path=build_tool_env(jobs)["PATH"])
    nproc = os.cpu_count() or 8

    menu_actions = [
        ("export", f"确认导出到目标目录并生成 {'help.bat' if IS_WINDOWS else 'help.sh'}  [Enter / y]"),
        ("set_jobs", f"修改编译并行度 -j (当前 -j{jobs})      [j]"),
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
        safe_addstr(stdscr, y, 1, "请选择操作 ([↑/↓] + [Enter]，或直接按快捷键 y/j/d/t/e/r/q):", curses.color_pair(4))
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
            )
            if decision == "export":
                return ExportPlan(
                    sdk=chosen_sdk,
                    board=chosen_board,
                    example=chosen_example,
                    export_type=chosen_type,
                    out_dir=chosen_dir,
                    jobs=chosen_jobs,
                )
            if decision == "set_jobs":
                new_jobs = tui_select_jobs(stdscr, chosen_jobs)
                if new_jobs is not None:
                    chosen_jobs = new_jobs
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


# ---------------------------------------------------------------------------
# Build scripts, VS Code compatibility & help.sh generation
# ---------------------------------------------------------------------------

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


def write_build_scripts_for_repo_or_freestanding(
    out_dir: Path,
    sdk: SdkInfo,
    board: str,
    ex: ExampleInfo,
    export_type: str,
    jobs: int = DEFAULT_JOBS,
) -> None:
    assert sdk.mcuxsdk_dir is not None
    default_jobs = max(1, jobs)

    if IS_WINDOWS:
        win_sdk_dir = wsl_to_win_path(sdk.mcuxsdk_dir, "\\")
        win_out_dir = wsl_to_win_path(out_dir, "\\")
        win_rel_path = ex.rel_path.replace("/", "\\")
        app_src_win = f"{win_sdk_dir}\\{win_rel_path}" if export_type == "repo" else win_out_dir
        core_opt = f"-Dcore_id={ex.core_id} " if ex.core_id else ""
        extra_cmake = f"-- {core_opt}" if core_opt else ""
        py_cmd = "python"
        build_debug_bat = (
            _win_bat_jobs_and_armgcc_header(default_jobs, parse_build_type=True)
            + 'set "SCRIPT_DIR=%~dp0"\n'
            + 'if "%SCRIPT_DIR:~-1%"=="\\" set "SCRIPT_DIR=%SCRIPT_DIR:~0,-1%"\n'
            + f'set "SDK_DIR={win_sdk_dir}"\n'
            + f'set "BOARD={board}"\n'
            + f'set "BUILD_DIR=%SCRIPT_DIR%\\build_%BUILD_TYPE%"\n'
            + f'echo ^>^>^> Building {ex.name} ({export_type}) [%BUILD_TYPE%] using -j%JOBS% ...\n'
            + 'cd /d "%SDK_DIR%" || exit /b 1\n'
            + f'{py_cmd} -m west build -b "%BOARD%" "{app_src_win}" -d "%BUILD_DIR%" --toolchain armgcc --config "%BUILD_TYPE%" "-o=-j%JOBS%" {extra_cmake}\n'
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
            'if exist "%SCRIPT_DIR%build_debug" rmdir /s /q "%SCRIPT_DIR%build_debug"\n'
            'if exist "%SCRIPT_DIR%build_release" rmdir /s /q "%SCRIPT_DIR%build_release"\n'
            'if exist "%SCRIPT_DIR%build" rmdir /s /q "%SCRIPT_DIR%build"\n'
            "echo ^>^>^> Cleaned build directories.\n"
        )
        for fname, body in (
            ("build_debug.bat", build_debug_bat),
            ("build_release.bat", build_release_bat),
            ("clean.bat", clean_bat),
        ):
            _write_crlf_text(out_dir / fname, body)
        return

    app_src = "${SDK_DIR}/" + ex.rel_path if export_type == "repo" else "${SCRIPT_DIR}"
    core_opt = f"-Dcore_id={ex.core_id} " if ex.core_id else ""
    extra_cmake = f"-- {core_opt}" if core_opt else ""

    build_debug = f"""#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)"
SDK_ROOT="{sdk.path}"
SDK_DIR="{sdk.mcuxsdk_dir}"
BOARD="{board}"
CORE_ID="{ex.core_id}"
JOBS="${{MCX_CLI_JOBS:-{default_jobs}}}"
BUILD_TYPE="debug"

while [ $# -gt 0 ]; do
  case "$1" in
    -j)
      if [ $# -ge 2 ]; then
        JOBS="$2"
        shift 2
        continue
      fi
      ;;
    -j*)
      JOBS="${{1#-j}}"
      shift
      continue
      ;;
    *)
      BUILD_TYPE="$1"
      ;;
  esac
  shift
done

export CMAKE_BUILD_PARALLEL_LEVEL="$JOBS"

if [ -z "${{ARMGCC_DIR:-}}" ]; then
  for cand in "$HOME/opt/arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi" "$HOME/toolchains/arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi"; do
    if [ -x "$cand/bin/arm-none-eabi-gcc" ]; then
      export ARMGCC_DIR="$cand"
      break
    fi
  done
fi
[ -d "$HOME/.local/bin" ] && export PATH="$HOME/.local/bin:$PATH"
[ -d "$HOME/.pyenv/shims" ] && export PATH="$HOME/.pyenv/shims:$PATH"
[ -n "${{ARMGCC_DIR:-}}" ] && export PATH="$ARMGCC_DIR/bin:$PATH"

BUILD_DIR="$SCRIPT_DIR/build_${{BUILD_TYPE}}"

echo ">>> Building {ex.name} ({export_type}) [$BUILD_TYPE] using -j$JOBS ..."
cd "$SDK_DIR"
west build -b "$BOARD" "{app_src}" -d "$BUILD_DIR" --toolchain armgcc --config "$BUILD_TYPE" -o="-j${{JOBS}}" {extra_cmake}
echo ">>> Build finished: $BUILD_DIR"
"""
    build_release = """#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$SCRIPT_DIR/build_debug.sh" release "$@"
"""
    clean_sh = """#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
rm -rf "$SCRIPT_DIR/build_debug" "$SCRIPT_DIR/build_release" "$SCRIPT_DIR/build"
echo ">>> Cleaned build directories."
"""
    for fname, body in (
        ("build_debug.sh", build_debug),
        ("build_release.sh", build_release),
        ("clean.sh", clean_sh),
    ):
        target = out_dir / fname
        target.write_text(body, encoding="utf-8")
        target.chmod(0o755)


def enhance_standalone_scripts(out_dir: Path, jobs: int = DEFAULT_JOBS) -> None:
    """Ensure standalone scripts run ninja with -j$JOBS / -j%JOBS% and auto-detect ARMGCC_DIR."""
    default_jobs = max(1, jobs)
    if IS_WINDOWS:
        bat_header = _win_bat_jobs_and_armgcc_header(default_jobs, parse_build_type=False)
        for bat_name in ("build_debug.bat", "build_release.bat", "build_all.bat"):
            bat_path = out_dir / bat_name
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

        if not (out_dir / "build_debug.bat").is_file() and (out_dir / "CMakeLists.txt").is_file():
            fallback_bat = (
                bat_header
                + 'cd /d "%~dp0" || exit /b 1\n'
                + 'cmake -G "Ninja" -DCMAKE_BUILD_TYPE=debug -DCMAKE_TOOLCHAIN_FILE=cmake/toolchain/toolchain.cmake .\n'
                + "if errorlevel 1 exit /b %errorlevel%\n"
                + "ninja -j%JOBS% 2> build_log.txt\n"
            )
            _write_crlf_text(out_dir / "build_debug.bat", fallback_bat)
        return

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
    for sh_name in ("build_debug.sh", "build_release.sh", "build_all.sh"):
        sh_path = out_dir / sh_name
        if not sh_path.is_file():
            continue
        try:
            content = sh_path.read_text(encoding="utf-8", errors="ignore").replace("\r\n", "\n")
            if "JOBS=" not in content and "NPROC=" not in content and re.search(r"(?m)(?:^|\s)ninja\b", content):
                header_inject = (
                    "#!/bin/sh\n"
                    + jobs_parse_block
                    + 'if [ -z "${ARMGCC_DIR:-}" ]; then\n'
                    '  for cand in "$HOME/opt/arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi" "$HOME/toolchains/arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi"; do\n'
                    '    [ -x "$cand/bin/arm-none-eabi-gcc" ] && export ARMGCC_DIR="$cand" && break\n'
                    "  done\n"
                    "fi\n"
                    '[ -n "${ARMGCC_DIR:-}" ] && export PATH="$ARMGCC_DIR/bin:$PATH"\n'
                    '[ -d "$HOME/.local/bin" ] && export PATH="$HOME/.local/bin:$PATH"\n'
                )
                content = re.sub(r"^#!/bin/(ba)?sh\s*\n", header_inject, content, count=1)
                content = re.sub(r"(?m)(^|[ \t])ninja\b(?!\s+-j)", r'\1ninja -j"$JOBS"', content)
                sh_path.write_text(content, encoding="utf-8")
                sh_path.chmod(0o755)
        except OSError:
            pass

    if not (out_dir / "build_debug.sh").is_file() and (out_dir / "CMakeLists.txt").is_file():
        script = (
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
            + jobs_parse_block
            + 'if [ -z "${ARMGCC_DIR:-}" ]; then\n'
            '  for cand in "$HOME/opt/arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi" "$HOME/toolchains/arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi"; do\n'
            '    [ -x "$cand/bin/arm-none-eabi-gcc" ] && export ARMGCC_DIR="$cand" && break\n'
            "  done\n"
            "fi\n"
            '[ -n "${ARMGCC_DIR:-}" ] && export PATH="$ARMGCC_DIR/bin:$PATH"\n'
            '[ -d "$HOME/.local/bin" ] && export PATH="$HOME/.local/bin:$PATH"\n'
            'cd "$SCRIPT_DIR"\n'
            'cmake -G "Ninja" -DCMAKE_BUILD_TYPE=debug -DCMAKE_TOOLCHAIN_FILE=cmake/toolchain/toolchain.cmake .\n'
            'ninja -j"$JOBS" 2>&1 | tee build_log.txt\n'
        )
        p = out_dir / "build_debug.sh"
        p.write_text(script, encoding="utf-8")
        p.chmod(0o755)


# ---------------------------------------------------------------------------
# MCUXpresso for VS Code compatibility metadata generation
# ---------------------------------------------------------------------------

def wsl_to_win_path(path: Path, slash: str = "/") -> str:
    s = str(path)
    if IS_WINDOWS:
        m_wsl = re.match(r"^/mnt/([a-zA-Z])(?:/(.*))?$", s)
        if m_wsl:
            drive = m_wsl.group(1).upper()
            rest = (m_wsl.group(2) or "").replace("/", slash)
            return f"{drive}:{slash}{rest}" if rest else f"{drive}:{slash}"
        return s.replace("\\", slash).replace("/", slash)
    m = re.match(r"^/mnt/([a-zA-Z])(?:/(.*))?$", s)
    if m:
        drive = m.group(1).lower()
        rest = (m.group(2) or "").replace("/", slash)
        return f"{drive}:{slash}{rest}" if rest else f"{drive}:{slash}"
    distro = os.environ.get("WSL_DISTRO_NAME", "").strip()
    if distro and s.startswith("/"):
        rel = s.lstrip("/").replace("/", slash)
        if slash == "\\":
            return f"\\\\wsl.localhost\\{distro}\\{rel}" if rel else f"\\\\wsl.localhost\\{distro}"
        return f"//wsl.localhost/{distro}/{rel}" if rel else f"//wsl.localhost/{distro}"
    wslpath_bin = shutil.which("wslpath")
    if wslpath_bin:
        try:
            res = subprocess.run([wslpath_bin, "-w", s], capture_output=True, text=True, timeout=2)
            if res.returncode == 0 and res.stdout.strip():
                win_p = res.stdout.strip()
                return win_p.replace("\\", slash) if slash != "\\" else win_p
        except Exception:
            pass
    return s.replace("/", slash)


def is_wsl() -> bool:
    """Return True if running inside WSL2/WSL1 on Windows."""
    if IS_WINDOWS:
        return False
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        proc_ver = Path("/proc/version").read_text(encoding="utf-8", errors="ignore")
        return ("microsoft" in proc_ver.lower()) or ("wsl" in proc_ver.lower())
    except OSError:
        return False


def _resolve_jlink_cmd_spec(
    jlink_path: Optional[Path],
    for_windows: bool,
) -> Tuple[str, str]:
    """
    Resolve J-Link command display string and configured executable path.
    Priority for display command:
      1) System PATH has JLink.exe / JLinkExe -> simplified command
      2) Else if jlink_path is configured     -> quoted full path
      3) Else                                 -> simplified command
    Returns (display_cmd, config_exec_path).
    """
    short_cmd = "JLink.exe" if for_windows else "JLinkExe"
    config_exec = ""
    if jlink_path is not None:
        resolved = (jlink_path / short_cmd) if jlink_path.is_dir() else jlink_path
        config_exec = wsl_to_win_path(resolved, "\\") if (for_windows and IS_WINDOWS) else str(resolved)

    if shutil.which(short_cmd) is not None:
        return short_cmd, config_exec
    if config_exec:
        return f'"{config_exec}"', config_exec
    return short_cmd, config_exec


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


def _bash_jlink_alias() -> Optional[Path]:
    """Read a literal Commander path without sourcing the user's shell startup file."""
    definition = ""
    try:
        with (Path.home() / ".bashrc").open(encoding="utf-8", errors="ignore") as stream:
            for line in stream:
                if re.match(r"^\s*alias\s+jlink=", line):
                    definition = line.partition("=")[2]
        values = shlex.split(definition, comments=True)
        if len(values) != 1:
            return None
        command = shlex.split(values[0])
    except (OSError, ValueError):
        return None
    if len(command) != 1:
        return None
    candidate = Path(command[0]).expanduser()
    if not candidate.is_absolute() or candidate.name.lower() not in ("jlink.exe", "jlinkexe"):
        return None
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate
    return None


def _find_jlink_executable(jlink_path: Optional[Path]) -> Optional[Path]:
    """Follow the generated scripts' executable search order before querying Commander."""
    windows = IS_WINDOWS or is_wsl()
    name = "JLink.exe" if windows else "JLinkExe"
    override = os.environ.get("JLINK_EXE")
    found = shutil.which(override or name)
    if found:
        return Path(found).absolute()
    path = Path(override) if override else jlink_path
    if path:
        candidate = path / name if path.is_dir() else path
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate.absolute()
        return None
    if not IS_WINDOWS:
        alias = _bash_jlink_alias()
        if alias:
            return alias
    if windows:
        for folder in ("Program Files", "Program Files (x86)"):
            root = Path("C:/" if IS_WINDOWS else "/mnt/c") / folder / "SEGGER"
            for candidate in sorted(root.glob("JLink*/JLink.exe")):
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    return candidate
    return None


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

    executable = _find_jlink_executable(jlink_path) if target else None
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
) -> Dict[str, str]:
    """Resolve exact ELF/BIN/SREC filenames and artifact directories for help.sh."""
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
        linux_art_dir = out_dir / "build_debug"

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


def write_help_sh(
    out_dir: Path,
    sdk: SdkInfo,
    board: str,
    ex: ExampleInfo,
    export_type: str,
    jobs: int = DEFAULT_JOBS,
    jlink_path: Optional[Path] = None,
    flash: Optional[_FlashHelp] = None,
) -> None:
    flash = flash or _flash_help(out_dir, sdk, board, ex, jlink_path)
    device_id = flash.device
    art = detect_artifact_names(out_dir, ex, export_type)
    win_out_dir = wsl_to_win_path(out_dir, "\\")
    default_jobs = max(1, jobs)
    wsl_env = is_wsl() and (not flash.executable or flash.executable.suffix.lower() == ".exe")
    jlink_disp_cmd, config_jlink_posix = _resolve_jlink_cmd_spec(flash.executable or jlink_path, for_windows=wsl_env)
    config_jlink_escaped = shlex.quote(config_jlink_posix)
    jlink_script_arg = (
        wsl_to_win_path(out_dir / "flash.jlink", "\\") if wsl_env else str(out_dir / "flash.jlink")
    )

    if export_type == "standalone":
        build_cmds = f"""  ./build_debug.sh                 # 当前目录 CMake + Ninja (-j{default_jobs}) 编译 (产物在工程根目录)
  ./build_debug.sh -j 12           # 临时覆盖并行线程数 (-j N 或 MCX_CLI_JOBS=12 ./build_debug.sh)
  ./build_release.sh               # 编译 Release (如有，同样支持 -j N)
  ./clean.sh                       # 清理构建产物"""
        vscode_art_note = f"  (注: 若用 Windows VS Code Preset 编译，产物位于 {win_out_dir}\\debug\\)"
    else:
        build_cmds = f"""  ./build_debug.sh                 # 多核并行编译 Debug 版本 (默认 -j{default_jobs}，产物位于 ./build_debug/)
  ./build_debug.sh -j 12           # 临时覆盖并行线程数 (-j N 或 MCX_CLI_JOBS=12 ./build_debug.sh)
  ./build_release.sh               # 多核并行编译 Release 版本 (产物位于 ./build_release/)
  ./clean.sh                       # 清理 ./build_debug 与 ./build_release
  # 或手动在 SDK 目录调用 west:
  cd "{sdk.mcuxsdk_dir}" && west build -p always -b {board} {ex.rel_path if export_type == "repo" else str(out_dir)} -d "{out_dir}/build_debug" --toolchain armgcc --config debug -o="-j{default_jobs}"{" -- -Dcore_id=" + ex.core_id if ex.core_id else ""}"""
        vscode_art_note = f"  (注: 若用 Windows VS Code Preset 编译，产物位于 {win_out_dir}\\debug\\)"

    objcopy_and_size_section = f"""[3] ELF 转 BIN / HEX / SREC 指令 (也可直接运行 ./help.sh --bin):
  arm-none-eabi-objcopy -O binary "{art['linux_elf']}" "{art['linux_bin']}"
  arm-none-eabi-objcopy -O ihex   "{art['linux_elf']}" "{art['linux_art_dir']}/{art['elf_name'][:-4]}.hex"
  arm-none-eabi-objcopy -O srec   "{art['linux_elf']}" "{art['linux_art_dir']}/{art['srec_name']}"

[4] 查看 Flash / RAM 占用指令 (也可直接运行 ./help.sh --size):
  # (1) 总览 (Flash ≈ text + data, RAM ≈ data + bss):
  arm-none-eabi-size -B "{art['linux_elf']}"
  # (2) 分段详细大小 (十六进制, 含 .text / .data / .bss / .m_interrupts 等):
  arm-none-eabi-size -A -x "{art['linux_elf']}"
  # (3) 排查占用最大的前 20 个函数/全局变量:
  arm-none-eabi-nm --size-sort --reverse-sort -C "{art['linux_elf']}" | head -n 20
  # (4) 查看各段链接地址 (VMA / LMA):
  arm-none-eabi-objdump -h "{art['linux_elf']}" """

    if device_id:
        west_flash_block = ""
        if export_type != "standalone":
            west_flash_block = f"""

  方式 B — WSL2 west flash (调试器接入 WSL2 后可用):
     cd "{sdk.mcuxsdk_dir}" && west flash -d "{out_dir}/build_debug\""""

        flash_commands = """    ./help.sh --jlink [--sn <SN>|--reset-sn]  # 生成 flash.jlink 并显示调用命令
    ./help.sh --flash [--sn <SN>|--reset-sn]  # 烧录当前 ELF (首次成功后自动保存序列号到 .jlink_sn)"""
        flash_section = f"""[5] {"WSL2 -> Windows JLink.exe" if wsl_env else "Linux JLinkExe"} 烧录指令 (目标设备: {device_id}):
  方式 A — J-Link SWD 命令行 (一键生成脚本: ./help.sh --jlink | 一键烧录: ./help.sh --flash):
     {jlink_disp_cmd} -device {device_id} -if SWD -speed 4000 -autoconnect 1 -NoGui 1 -ExitOnError 1 -CommandFile "{jlink_script_arg}"
     # 或交互模式依次输入:
     # J-Link> h -> loadfile "{art['win_elf'] if wsl_env else art['linux_elf']}" -> r -> g -> q{west_flash_block}"""
    else:
        flash_commands = ""
        flash_section = "[5] 未确认 J-Link 目标，已停用 --jlink 和 --flash。"
    flash_section += "\n\n" + "\n".join(f"  {line}" for line in flash.notes)

    help_content = f"""#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)"
if [ -z "${{ARMGCC_DIR:-}}" ]; then
  for cand in "$HOME/opt/arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi" "$HOME/toolchains/arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi"; do
    [ -x "$cand/bin/arm-none-eabi-gcc" ] && export ARMGCC_DIR="$cand" && break
  done
fi
[ -n "${{ARMGCC_DIR:-}}" ] && export PATH="$ARMGCC_DIR/bin:$PATH"

DEFAULT_ELF="{art['linux_elf']}"
DEFAULT_BIN="{art['linux_bin']}"
JLINK_DEVICE="{device_id}"
CONFIG_JLINK_PATH={config_jlink_escaped}
JLINK_SN_FILE="$SCRIPT_DIR/.jlink_sn"
ENV_JLINK_SN="${{JLINK_SN:-}}"
JLINK_SN=""
EXPLICIT_SN=0
RESET_SN=0
SN_FROM_FILE=0

is_wsl() {{
  [ -n "${{WSL_DISTRO_NAME:-}}" ] && return 0
  grep -qiE 'microsoft|wsl' /proc/version 2>/dev/null
}}

parse_jlink_sn_args() {{
  while [ $# -gt 0 ]; do
    case "$1" in
      --sn)
        if [ $# -lt 2 ] || [ -z "${{2:-}}" ]; then
          echo "[错误] --sn 需要指定 J-Link 序列号" >&2
          exit 1
        fi
        JLINK_SN="$2"
        EXPLICIT_SN=1
        shift 2
        ;;
      --sn=*)
        JLINK_SN="${{1#--sn=}}"
        if [ -z "$JLINK_SN" ]; then
          echo "[错误] --sn= 需要指定 J-Link 序列号" >&2
          exit 1
        fi
        EXPLICIT_SN=1
        shift
        ;;
      --reset-sn)
        RESET_SN=1
        rm -f "$JLINK_SN_FILE"
        shift
        ;;
      *)
        echo "[错误] 未知参数: $1" >&2
        exit 1
        ;;
    esac
  done
}}

load_jlink_sn() {{
  if [ -n "$JLINK_SN" ]; then
    return 0
  fi
  if [ "$RESET_SN" -eq 0 ] && [ -n "$ENV_JLINK_SN" ]; then
    JLINK_SN="$ENV_JLINK_SN"
    return 0
  fi
  if [ "$RESET_SN" -eq 0 ] && [ -f "$JLINK_SN_FILE" ]; then
    JLINK_SN="$(tr -d '[:space:]' < "$JLINK_SN_FILE" 2>/dev/null || true)"
    if [ -n "$JLINK_SN" ]; then
      SN_FROM_FILE=1
    fi
  fi
}}

save_jlink_sn() {{
  local sn="$1"
  [ -n "$sn" ] || return 0
  local prev=""
  if [ -f "$JLINK_SN_FILE" ]; then
    prev="$(tr -d '[:space:]' < "$JLINK_SN_FILE" 2>/dev/null || true)"
  fi
  if [ "$prev" != "$sn" ]; then
    printf '%s\n' "$sn" > "$JLINK_SN_FILE"
    echo ">>> 已保存 J-Link 序列号到 $JLINK_SN_FILE: $sn (下次将自动使用 -SelectEmuBySN $sn)"
  fi
}}

build_jlink_cmd_args() {{
  JLINK_EXEC_ARGS=(-device "$JLINK_DEVICE" -if SWD -speed 4000 -autoconnect 1)
  JLINK_DISP_EXTRA="-NoGui 1"
  if [ -n "$JLINK_SN" ]; then
    JLINK_EXEC_ARGS+=(-SelectEmuBySN "$JLINK_SN" -NoGui 1)
    JLINK_DISP_EXTRA="-SelectEmuBySN $JLINK_SN -NoGui 1"
  fi
  JLINK_EXEC_ARGS+=(-ExitOnError 1 -CommandFile "$JLINK_CMD_FILE_ARG")
}}

find_elf() {{
  if [ -f "$DEFAULT_ELF" ]; then
    echo "$DEFAULT_ELF"
    return 0
  fi
  local found
  found="$(find "$SCRIPT_DIR" -maxdepth 3 -name "*.elf" 2>/dev/null | head -n 1 || true)"
  if [ -n "$found" ]; then
    echo "$found"
    return 0
  fi
  echo "[错误] 未找到 ELF 文件，请先执行 ./build_debug.sh 编译！" >&2
  return 1
}}

resolve_jlink() {{
  local short_cmd="JLinkExe"
  if is_wsl; then
    short_cmd="JLink.exe"
  fi
  JLINK_SHORT="$short_cmd"
  JLINK_BIN=""
  JLINK_SHOW="$short_cmd"

  if [ -n "${{JLINK_EXE:-}}" ]; then
    local env_cand="$JLINK_EXE"
    if [ -d "$env_cand" ]; then
      env_cand="${{env_cand%/}}/$short_cmd"
    fi
    JLINK_BIN="$env_cand"
    JLINK_SHOW="\\"$env_cand\\""
    return 0
  fi

  if command -v "$short_cmd" >/dev/null 2>&1; then
    JLINK_BIN="$(command -v "$short_cmd")"
    JLINK_SHOW="$short_cmd"
    return 0
  fi

  if [ -n "$CONFIG_JLINK_PATH" ]; then
    local cfg_cand="$CONFIG_JLINK_PATH"
    if [ -d "$cfg_cand" ]; then
      cfg_cand="${{cfg_cand%/}}/$short_cmd"
    fi
    JLINK_BIN="$cfg_cand"
    JLINK_SHOW="\\"$cfg_cand\\""
    return 0
  fi
}}

generate_jlink_script() {{
  if [ -z "$JLINK_DEVICE" ]; then
    echo "[错误] 无法确认 J-Link 目标，请查阅 {flash.url}" >&2
    return 1
  fi
  local fw_file fw_arg
  fw_file="$(find_elf)"
  JLINK_SCRIPT="$SCRIPT_DIR/flash.jlink"
  if is_wsl && [[ "${{JLINK_BIN:-$JLINK_SHORT}}" == *.[eE][xX][eE] ]] && command -v wslpath >/dev/null 2>&1; then
    fw_arg="$(wslpath -w "$fw_file")"
    JLINK_CMD_FILE_ARG="$(wslpath -w "$JLINK_SCRIPT")"
  else
    fw_arg="$fw_file"
    JLINK_CMD_FILE_ARG="$JLINK_SCRIPT"
  fi

  cat > "$JLINK_SCRIPT" <<JEOF
r
h
loadfile "$fw_arg"
r
g
q
JEOF
}}

case "${{1:-}}" in
  --size|-s)
    ELF_FILE="$(find_elf)"
    echo ">>> ELF: $ELF_FILE"
    echo "--- Summary (Flash ≈ text + data, RAM ≈ data + bss) ---"
    arm-none-eabi-size -B "$ELF_FILE"
    echo "--- Sections (-A -x) ---"
    arm-none-eabi-size -A -x "$ELF_FILE"
    exit 0
    ;;
  --bin|-b)
    ELF_FILE="$(find_elf)"
    OUT_BIN="${{ELF_FILE%.elf}}.bin"
    if [ "$ELF_FILE" = "$DEFAULT_ELF" ]; then
      OUT_BIN="$DEFAULT_BIN"
    fi
    arm-none-eabi-objcopy -O binary "$ELF_FILE" "$OUT_BIN"
    echo ">>> 已生成 BIN: $OUT_BIN ($(ls -lh "$OUT_BIN" | awk '{{print $5}}'))"
    exit 0
    ;;
  --jlink|-j)
    shift
    parse_jlink_sn_args "$@"
    load_jlink_sn
    resolve_jlink
    generate_jlink_script
    if [ "$EXPLICIT_SN" -eq 1 ] && [ -n "$JLINK_SN" ]; then
      save_jlink_sn "$JLINK_SN"
    fi
    build_jlink_cmd_args
    echo ">>> 已生成 J-Link 烧录脚本: $JLINK_SCRIPT"
    if [ -n "$JLINK_SN" ]; then
      echo ">>> 已绑定 J-Link S/N: $JLINK_SN (配置文件: $JLINK_SN_FILE)"
    fi
    if is_wsl; then
      echo ">>> 运行环境: WSL2 (跨系统调用 Windows $JLINK_SHORT)"
    else
      echo ">>> 运行环境: Linux ($JLINK_SHORT)"
    fi
    echo "--- 脚本内容 ($JLINK_SCRIPT) ---"
    cat "$JLINK_SCRIPT"
    echo "--- 调用指令 ---"
    echo "$JLINK_SHOW -device $JLINK_DEVICE -if SWD -speed 4000 -autoconnect 1 $JLINK_DISP_EXTRA -ExitOnError 1 -CommandFile \\"$JLINK_CMD_FILE_ARG\\""
    echo ""
    echo "提示: 可直接运行 ./help.sh --flash 一键执行烧录 (可用 --sn <SN> 指定或 --reset-sn 清除绑定)。"
    exit 0
    ;;
  --flash|-f)
    shift
    parse_jlink_sn_args "$@"
    load_jlink_sn
    resolve_jlink
    generate_jlink_script
    if [ -z "$JLINK_BIN" ] && is_wsl; then
      for cand in "/mnt/c/Program Files/SEGGER"/JLink*/JLink.exe "/mnt/c/Program Files (x86)/SEGGER"/JLink*/JLink.exe; do
        if [ -x "$cand" ] || [ -f "$cand" ]; then
          JLINK_BIN="$cand"
          break
        fi
      done
    fi
    build_jlink_cmd_args
    if [ -z "$JLINK_BIN" ]; then
      echo "[错误] 未找到可用的 $JLINK_SHORT。" >&2
      echo "  可通过以下任一方式配置后重试:" >&2
      echo "    1) mcx-cli init --jlink-path \\"/mnt/c/Program Files/SEGGER/JLink/JLink.exe\\"" >&2
      echo "    2) JLINK_EXE=\\"/mnt/c/Program Files/SEGGER/JLink/JLink.exe\\" ./help.sh --flash" >&2
      echo "    3) 手动运行: $JLINK_SHOW -device $JLINK_DEVICE -if SWD -speed 4000 -autoconnect 1 $JLINK_DISP_EXTRA -ExitOnError 1 -CommandFile \\"$JLINK_CMD_FILE_ARG\\"" >&2
      exit 1
    fi
    if [ ! -e "$JLINK_BIN" ] && ! command -v "$JLINK_BIN" >/dev/null 2>&1; then
      echo "[错误] 配置的 J-Link 路径不存在: $JLINK_BIN" >&2
      exit 1
    fi
    if [ -n "$JLINK_SN" ]; then
      echo ">>> 使用 $JLINK_BIN 烧录 $JLINK_DEVICE (S/N: $JLINK_SN) ..."
    else
      echo ">>> 使用 $JLINK_BIN 烧录 $JLINK_DEVICE ..."
    fi
    TMP_JLINK_LOG="$(mktemp)"
    set +e
    "$JLINK_BIN" "${{JLINK_EXEC_ARGS[@]}}" 2>&1 | tee "$TMP_JLINK_LOG"
    JLINK_RC=${{PIPESTATUS[0]}}
    set -e
    if [ "$JLINK_RC" -ne 0 ] && [ "$SN_FROM_FILE" -eq 1 ] && ! tr -d '\\r' < "$TMP_JLINK_LOG" | grep -qiE 'Connecting to J-Link via USB\\.\\.\\.O\\.K\\.|Firmware:'; then
      echo "[警告] 未找到已绑定的 J-Link (S/N: $JLINK_SN)，回退为自动选择新的 J-Link 重试烧录..." >&2
      JLINK_SN=""
      SN_FROM_FILE=0
      build_jlink_cmd_args
      set +e
      "$JLINK_BIN" "${{JLINK_EXEC_ARGS[@]}}" 2>&1 | tee "$TMP_JLINK_LOG"
      JLINK_RC=${{PIPESTATUS[0]}}
      set -e
    fi
    if [ "$JLINK_RC" -eq 0 ]; then
      DETECTED_SN="$(tr -d '\\r' < "$TMP_JLINK_LOG" | sed -nE 's/.*(S\\/N|Serial [Nn]umber)[[:space:]]*:[[:space:]]*([0-9]+).*/\\2/p' | tail -n 1 || true)"
      FINAL_SN="${{DETECTED_SN:-$JLINK_SN}}"
      if [ -n "$FINAL_SN" ]; then
        save_jlink_sn "$FINAL_SN"
      fi
    fi
    rm -f "$TMP_JLINK_LOG"
    exit "$JLINK_RC"
    ;;
esac

cat << 'EOF'
========================================================================
  MCX-CLI 导出工程使用说明 ({ex.name})
========================================================================
  快捷子命令:
    ./help.sh            # 显示本说明
    ./help.sh --size     # 直接查看当前编译产物 Flash / RAM 占用
    ./help.sh --bin      # 直接将当前 ELF 转换为 BIN 文件
{flash_commands}

[1] 工程与产物信息:
  SDK        : {sdk.name} ({sdk.version})
  SDK 路径   : {sdk.path}
  Board      : {board}{" (core_id=" + ex.core_id + ")" if ex.core_id else ""}
  Example    : {ex.name} ({ex.rel_path})
  导出模式   : {export_type}
  工程目录   : {out_dir}
  预期 ELF   : {art['elf_name']}
    WSL2     : {art['linux_elf']}
    Windows  : {art['win_elf']}
  预期 BIN   : {art['bin_name']}
    WSL2     : {art['linux_bin']}
    Windows  : {art['win_bin']}
{vscode_art_note}
  生成时间   : {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}

[2] 编译方法:
{build_cmds}

  环境变量提示 (已写入 ~/.bashrc 则无需重复执行):
  export ARMGCC_DIR="$HOME/opt/arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi"
  export PATH="$HOME/opt/ruby-3.2.6/bin:$ARMGCC_DIR/bin:$HOME/.local/bin:$PATH"

{objcopy_and_size_section}

{flash_section}

[IDE 兼容] Windows MCUXpresso for VS Code 说明:
  - 已生成 .vscode/(mcuxpresso-tools.json, settings.json, c_cpp_properties.json, tasks.json, launch.json)
    以及 CMakePresets.json / mcux_include.json，可直接用 Windows VS Code 打开或从 MCUXpresso 插件导入。
  - 已默认配置 "cmake.configureOnOpen": false 避免打开即卡死；WSL2 构建目录与 Windows debug/ 目录隔离。
  - 如需导出 IAR / MCUXpresso IDE 工程，可使用 NXP 官方 west -t guiproject 命令：
    cd "{sdk.mcuxsdk_dir}" && west build -b {board} {ex.rel_path} --toolchain iar -t guiproject{" -Dcore_id=" + ex.core_id if ex.core_id else ""} --pristine
========================================================================
EOF
"""
    help_path = out_dir / "help.sh"
    help_path.write_text(help_content, encoding="utf-8")
    help_path.chmod(0o755)


def write_help_bat(
    out_dir: Path,
    sdk: SdkInfo,
    board: str,
    ex: ExampleInfo,
    export_type: str,
    jobs: int = DEFAULT_JOBS,
    jlink_path: Optional[Path] = None,
    flash: Optional[_FlashHelp] = None,
) -> None:
    """Generate Windows-native help.bat containing only Windows paths and ARMGCC_DIR setup guidance."""
    assert sdk.mcuxsdk_dir is not None
    flash = flash or _flash_help(out_dir, sdk, board, ex, jlink_path)
    device_id = flash.device
    art = detect_artifact_names(out_dir, ex, export_type)
    win_sdk_path = wsl_to_win_path(sdk.path, "\\")
    win_mcuxsdk_dir = wsl_to_win_path(sdk.mcuxsdk_dir, "\\")
    win_out_dir = wsl_to_win_path(out_dir, "\\")
    win_hex = f"{art['win_art_dir']}\\{art['elf_name'][:-4]}.hex"
    default_jobs = max(1, jobs)
    jlink_disp_cmd, config_jlink_win = _resolve_jlink_cmd_spec(jlink_path, for_windows=True)
    config_jlink_win = config_jlink_win.replace('"', "")
    win_jlink_script = f"{win_out_dir}\\flash.jlink"

    detected_tc = detect_armgcc_dir()
    example_tc_win = (
        wsl_to_win_path(detected_tc, "\\")
        if detected_tc
        else "%USERPROFILE%\\.mcuxpressotools\\arm-gnu-toolchain-14.2.rel1-mingw-w64-x86_64-arm-none-eabi"
    )

    win_rel_path = ex.rel_path.replace("/", "\\")
    if export_type == "standalone":
        build_cmds = f"""  build_debug.bat                  # 当前目录 CMake + Ninja (-j{default_jobs}) 编译 (产物在工程根目录)
  build_debug.bat -j 12            # 临时覆盖并行线程数 (-j N 或 set MCX_CLI_JOBS=12)
  build_release.bat                # 编译 Release (如有，同样支持 -j N)
  clean.bat                        # 清理构建产物"""
    else:
        app_arg = win_rel_path if export_type == "repo" else win_out_dir
        core_flag = f" -- -Dcore_id={ex.core_id}" if ex.core_id else ""
        build_cmds = f"""  build_debug.bat                  # 多核并行编译 Debug 版本 (默认 -j{default_jobs}，产物位于 .\\build_debug\\)
  build_debug.bat -j 12            # 临时覆盖并行线程数 (-j N 或 set MCX_CLI_JOBS=12)
  build_release.bat                # 多核并行编译 Release 版本 (产物位于 .\\build_release\\)
  clean.bat                        # 清理 .\\build_debug 与 .\\build_release
  # 或手动在 SDK 目录调用 west:
  cd /d "{win_mcuxsdk_dir}" && python -m west build -p always -b {board} "{app_arg}" -d "{win_out_dir}\\build_debug" --toolchain armgcc --config debug -o=-j{default_jobs}{core_flag}"""

    vscode_art_note = f"  (注: 若用 Windows VS Code Preset 编译，产物位于 {win_out_dir}\\debug\\)"

    objcopy_and_size_section = f"""[3] ELF 转 BIN / HEX / SREC 指令 (也可直接运行 help.bat --bin):
  arm-none-eabi-objcopy -O binary "{art['win_elf']}" "{art['win_bin']}"
  arm-none-eabi-objcopy -O ihex   "{art['win_elf']}" "{win_hex}"
  arm-none-eabi-objcopy -O srec   "{art['win_elf']}" "{art['win_srec']}"

[4] 查看 Flash / RAM 占用指令 (也可直接运行 help.bat --size):
  # (1) 总览 (Flash ~= text + data, RAM ~= data + bss):
  arm-none-eabi-size -B "{art['win_elf']}"
  # (2) 分段详细大小 (十六进制, 含 .text / .data / .bss / .m_interrupts 等):
  arm-none-eabi-size -A -x "{art['win_elf']}"
  # (3) 排查占用最大的前 20 个函数/全局变量:
  arm-none-eabi-nm --size-sort --reverse-sort -C "{art['win_elf']}" | more
  # (4) 查看各段链接地址 (VMA / LMA):
  arm-none-eabi-objdump -h "{art['win_elf']}" """

    if device_id:
        west_flash_block = ""
        if export_type != "standalone":
            west_flash_block = f"""

  方式 B — Windows west flash:
     cd /d "{win_mcuxsdk_dir}" && python -m west flash -d "{win_out_dir}\\build_debug\""""

        flash_commands = """    help.bat --jlink [--sn <SN>|--reset-sn]  # 生成 flash.jlink 并显示调用命令
    help.bat --flash [--sn <SN>|--reset-sn]  # 烧录当前 ELF (首次成功后自动保存序列号到 .jlink_sn)"""
        flash_section = f"""[5] Windows 端烧录指令 (目标设备: {device_id}):
  方式 A — Windows JLink.exe SWD 命令行 (一键生成脚本: help.bat --jlink | 一键烧录: help.bat --flash):
     {jlink_disp_cmd} -device {device_id} -if SWD -speed 4000 -autoconnect 1 -NoGui 1 -ExitOnError 1 -CommandFile "{win_jlink_script}"
     # 或交互模式依次输入:
     # J-Link> h -> loadfile "{art['win_elf']}" -> r -> g -> q{west_flash_block}"""
    else:
        flash_commands = ""
        flash_section = "[5] 未确认 J-Link 目标，已停用 --jlink 和 --flash。"
    flash_section += "\n\n" + "\n".join(f"  {line}" for line in flash.notes)

    help_text = f"""========================================================================
  MCX-CLI 导出工程使用说明 ({ex.name})
========================================================================
  快捷子命令:
    help.bat            # 显示本说明
    help.bat --size     # 直接查看当前编译产物 Flash / RAM 占用
    help.bat --bin      # 直接将当前 ELF 转换为 BIN 文件
{flash_commands}

[1] 工程与产物信息:
  SDK        : {sdk.name} ({sdk.version})
  SDK 路径   : {win_sdk_path}
  Board      : {board}{" (core_id=" + ex.core_id + ")" if ex.core_id else ""}
  Example    : {ex.name} ({win_rel_path})
  导出模式   : {export_type}
  工程目录   : {win_out_dir}
  预期 ELF   : {art['win_elf']}
  预期 BIN   : {art['win_bin']}
{vscode_art_note}
  生成时间   : {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}

[2] 编译方法:
{build_cmds}

[环境变量提醒] Windows 必须配置 ARMGCC_DIR 与 PATH (重要):
  MCUXpresso Installer 不会自动配置系统环境变量 ARMGCC_DIR 或 PATH，也未做说明！
  1) 配置 ARMGCC_DIR 为 Arm GNU Toolchain 解压根目录:
     setx ARMGCC_DIR "{example_tc_win}"
  2) 如需在终端手动使用 arm-none-eabi-objcopy (转 .bin) / arm-none-eabi-size (看大小)，
     还需将 %ARMGCC_DIR%\\bin 加入 Windows PATH；或在当前终端临时设置:
     PowerShell: $env:PATH = "{example_tc_win}\\bin;$env:PATH"
     CMD       : set "PATH={example_tc_win}\\bin;%PATH%"
  (直接运行 build_debug.bat / help.bat 时，若命令不在 PATH 中会自动尝试探测并临时注入)

{objcopy_and_size_section}

{flash_section}

[IDE 兼容] Windows MCUXpresso for VS Code 说明:
  - 已生成 .vscode\\(mcuxpresso-tools.json, settings.json, c_cpp_properties.json, tasks.json, launch.json)
    以及 CMakePresets.json / mcux_include.json，可直接用 Windows VS Code 打开或从 MCUXpresso 插件导入。
  - 已默认配置 "cmake.configureOnOpen": false 避免打开即卡死；命令行与 VS Code debug\\ 目录均使用 Windows 原生工具链。
  - 如需导出 IAR / MCUXpresso IDE 工程，可使用 NXP 官方 west -t guiproject 命令：
    cd /d "{win_mcuxsdk_dir}" && python -m west build -b {board} {ex.rel_path} --toolchain iar -t guiproject{" -Dcore_id=" + ex.core_id if ex.core_id else ""} --pristine
========================================================================
"""

    bat_body = (
        "@echo off\n"
        "setlocal\n"
        "chcp 65001 >nul\n"
        'set "SCRIPT_DIR=%~dp0"\n'
        'if "%SCRIPT_DIR:~-1%"=="\\" set "SCRIPT_DIR=%SCRIPT_DIR:~0,-1%"\n'
        "where arm-none-eabi-objcopy >nul 2>&1\n"
        "if errorlevel 1 goto :need_armgcc_path\n"
        "where arm-none-eabi-size >nul 2>&1\n"
        "if errorlevel 1 goto :need_armgcc_path\n"
        "goto :armgcc_ready\n\n"
        ":need_armgcc_path\n"
        'if "%ARMGCC_DIR%"=="" (\n'
        '    for /d %%D in ("%USERPROFILE%\\.mcuxpressotools\\arm-gnu-toolchain-*") do (\n'
        '        if exist "%%~fD\\bin\\arm-none-eabi-gcc.exe" (\n'
        '            set "ARMGCC_DIR=%%~fD"\n'
        "            goto :armgcc_inject\n"
        "        )\n"
        "    )\n"
        ")\n"
        ":armgcc_inject\n"
        'if not "%ARMGCC_DIR%"=="" set "PATH=%ARMGCC_DIR%\\bin;%PATH%"\n\n'
        ":armgcc_ready\n"
        "verify >nul\n"
        f'set "DEFAULT_ELF={art["win_elf"]}"\n'
        f'set "DEFAULT_BIN={art["win_bin"]}"\n'
        f'set "JLINK_DEVICE={device_id}"\n'
        f'set "CONFIG_JLINK_PATH={config_jlink_win}"\n'
        'set "JLINK_SN_FILE=%SCRIPT_DIR%\\.jlink_sn"\n'
        'set "ENV_JLINK_SN=%JLINK_SN%"\n'
        'set "JLINK_SN="\n'
        'set "EXPLICIT_SN=0"\n'
        'set "RESET_SN=0"\n'
        'set "SN_FROM_FILE=0"\n\n'
        'if /i "%~1"=="--size" goto :do_size\n'
        'if /i "%~1"=="-s" goto :do_size\n'
        'if /i "%~1"=="--bin" goto :do_bin\n'
        'if /i "%~1"=="-b" goto :do_bin\n'
        'if /i "%~1"=="--jlink" goto :do_jlink\n'
        'if /i "%~1"=="-j" goto :do_jlink\n'
        'if /i "%~1"=="--flash" goto :do_flash\n'
        'if /i "%~1"=="-f" goto :do_flash\n'
        "goto :show_help\n\n"
        ":find_elf\n"
        'set "ELF_FILE="\n'
        'if exist "%DEFAULT_ELF%" (\n'
        '    set "ELF_FILE=%DEFAULT_ELF%"\n'
        "    exit /b 0\n"
        ")\n"
        'for /r "%SCRIPT_DIR%" %%F in (*.elf) do (\n'
        '    set "ELF_FILE=%%~fF"\n'
        "    exit /b 0\n"
        ")\n"
        "echo [ERROR] ELF file not found. Please run build_debug.bat first. 1>&2\n"
        "exit /b 1\n\n"
        ":resolve_jlink\n"
        'set "JLINK_BIN="\n'
        'set "JLINK_SHOW=JLink.exe"\n'
        'if not "%JLINK_EXE%"=="" (\n'
        '    set "JLINK_BIN=%JLINK_EXE%"\n'
        '    if exist "%JLINK_EXE%\\JLink.exe" set "JLINK_BIN=%JLINK_EXE%\\JLink.exe"\n'
        "    goto :resolve_jlink_show_custom\n"
        ")\n"
        "where JLink.exe >nul 2>&1\n"
        "if not errorlevel 1 (\n"
        '    for /f "delims=" %%J in (\'where JLink.exe\') do (\n'
        '        set "JLINK_BIN=%%~fJ"\n'
        '        set "JLINK_SHOW=JLink.exe"\n'
        "        exit /b 0\n"
        "    )\n"
        ")\n"
        'if not "%CONFIG_JLINK_PATH%"=="" (\n'
        '    set "JLINK_BIN=%CONFIG_JLINK_PATH%"\n'
        '    if exist "%CONFIG_JLINK_PATH%\\JLink.exe" set "JLINK_BIN=%CONFIG_JLINK_PATH%\\JLink.exe"\n'
        "    goto :resolve_jlink_show_custom\n"
        ")\n"
        "exit /b 0\n\n"
        ":resolve_jlink_show_custom\n"
        'set "JLINK_SHOW="%JLINK_BIN%""\n'
        "exit /b 0\n\n"
        ":parse_jlink_sn_args\n"
        'if "%~1"=="" exit /b 0\n'
        'if /i "%~1"=="--sn" (\n'
        '    if "%~2"=="" (\n'
        "        echo [ERROR] --sn requires a J-Link serial number. 1>&2\n"
        "        exit /b 1\n"
        "    )\n"
        '    set "JLINK_SN=%~2"\n'
        '    set "EXPLICIT_SN=1"\n'
        "    shift\n"
        "    shift\n"
        "    goto :parse_jlink_sn_args\n"
        ")\n"
        'if /i "%~1"=="--reset-sn" (\n'
        '    set "RESET_SN=1"\n'
        '    if exist "%JLINK_SN_FILE%" del /f /q "%JLINK_SN_FILE%" >nul 2>&1\n'
        "    shift\n"
        "    goto :parse_jlink_sn_args\n"
        ")\n"
        "echo [ERROR] Unknown argument: %~1 1>&2\n"
        "exit /b 1\n\n"
        ":load_jlink_sn\n"
        'if not "%JLINK_SN%"=="" goto :build_jlink_sn_args\n'
        'if "%RESET_SN%"=="0" if not "%ENV_JLINK_SN%"=="" (\n'
        '    set "JLINK_SN=%ENV_JLINK_SN%"\n'
        "    goto :build_jlink_sn_args\n"
        ")\n"
        'if "%RESET_SN%"=="0" if exist "%JLINK_SN_FILE%" (\n'
        '    for /f "usebackq tokens=1" %%S in ("%JLINK_SN_FILE%") do set "JLINK_SN=%%S"\n'
        ")\n"
        'if "%RESET_SN%"=="0" if not "%JLINK_SN%"=="" set "SN_FROM_FILE=1"\n'
        ":build_jlink_sn_args\n"
        'set "JLINK_EXEC_SN_ARGS="\n'
        'set "JLINK_DISP_SN_ARGS=-NoGui 1"\n'
        'if not "%JLINK_SN%"=="" (\n'
        '    set "JLINK_EXEC_SN_ARGS=-SelectEmuBySN %JLINK_SN% -NoGui 1"\n'
        '    set "JLINK_DISP_SN_ARGS=-SelectEmuBySN %JLINK_SN% -NoGui 1"\n'
        ")\n"
        "exit /b 0\n\n"
        ":save_jlink_sn\n"
        'if "%~1"=="" exit /b 0\n'
        'set "PREV_SN="\n'
        'if exist "%JLINK_SN_FILE%" (\n'
        '    for /f "usebackq tokens=1" %%S in ("%JLINK_SN_FILE%") do set "PREV_SN=%%S"\n'
        ")\n"
        'if "%PREV_SN%"=="%~1" exit /b 0\n'
        '> "%JLINK_SN_FILE%" echo %~1\n'
        'echo ^>^>^> Saved J-Link S/N to %JLINK_SN_FILE%: %~1 ^(next flash will use -SelectEmuBySN %~1^)\n'
        "exit /b 0\n\n"
        ":save_jlink_after_flash\n"
        'set "FINAL_SN=%DETECTED_SN%"\n'
        'if "%FINAL_SN%"=="" set "FINAL_SN=%JLINK_SN%"\n'
        'if not "%FINAL_SN%"=="" call :save_jlink_sn "%FINAL_SN%"\n'
        "exit /b 0\n\n"
        ":fallback_retry_flash\n"
        'echo [WARN] Saved J-Link ^(S/N: %JLINK_SN%^) not found, falling back to auto-select a new J-Link... 1>&2\n'
        'set "JLINK_SN="\n'
        'set "SN_FROM_FILE=0"\n'
        'set "JLINK_EXEC_SN_ARGS="\n'
        '"%JLINK_BIN%" -device %JLINK_DEVICE% -if SWD -speed 4000 -autoconnect 1 -ExitOnError 1 -CommandFile "%JLINK_SCRIPT%" > "%JLINK_LOG%" 2>&1\n'
        'set "JLINK_RC=%errorlevel%"\n'
        'type "%JLINK_LOG%"\n'
        "exit /b 0\n\n"
        ":generate_jlink_script\n"
        "if not defined JLINK_DEVICE (\n"
        f"    echo [ERROR] Unknown J-Link target. See {flash.url} 1>&2\n"
        "    exit /b 1\n"
        ")\n"
        "call :find_elf || exit /b 1\n"
        'set "JLINK_SCRIPT=%SCRIPT_DIR%\\flash.jlink"\n'
        "(\n"
        "    echo r\n"
        "    echo h\n"
        '    echo loadfile "%ELF_FILE%"\n'
        "    echo r\n"
        "    echo g\n"
        "    echo q\n"
        ') > "%JLINK_SCRIPT%"\n'
        "exit /b 0\n\n"
        ":do_size\n"
        "call :find_elf || exit /b 1\n"
        'echo ^>^>^> ELF: %ELF_FILE%\n'
        "echo --- Summary ^(Flash ~= text + data, RAM ~= data + bss^) ---\n"
        'arm-none-eabi-size -B "%ELF_FILE%"\n'
        "echo --- Sections ^(-A -x^) ---\n"
        'arm-none-eabi-size -A -x "%ELF_FILE%"\n'
        "exit /b 0\n\n"
        ":do_bin\n"
        "call :find_elf || exit /b 1\n"
        'if /i "%ELF_FILE%"=="%DEFAULT_ELF%" (\n'
        '    set "OUT_BIN=%DEFAULT_BIN%"\n'
        ") else (\n"
        '    for %%F in ("%ELF_FILE%") do set "OUT_BIN=%%~dpnF.bin"\n'
        ")\n"
        'arm-none-eabi-objcopy -O binary "%ELF_FILE%" "%OUT_BIN%"\n'
        "if errorlevel 1 exit /b %errorlevel%\n"
        'for %%F in ("%OUT_BIN%") do echo ^>^>^> Generated BIN: %OUT_BIN% ^(%%~zF bytes^)\n'
        "exit /b 0\n\n"
        ":do_jlink\n"
        "shift\n"
        "call :parse_jlink_sn_args %1 %2 %3 %4 || exit /b 1\n"
        "call :load_jlink_sn\n"
        "call :resolve_jlink\n"
        "call :generate_jlink_script || exit /b 1\n"
        'if "%EXPLICIT_SN%"=="1" if not "%JLINK_SN%"=="" call :save_jlink_sn "%JLINK_SN%"\n'
        'echo ^>^>^> Generated J-Link script: %JLINK_SCRIPT%\n'
        'if not "%JLINK_SN%"=="" echo ^>^>^> Bound J-Link S/N: %JLINK_SN%\n'
        "echo --- Script Content ---\n"
        'type "%JLINK_SCRIPT%"\n'
        "echo --- Command ---\n"
        'echo %JLINK_SHOW% -device %JLINK_DEVICE% -if SWD -speed 4000 -autoconnect 1 %JLINK_DISP_SN_ARGS% -ExitOnError 1 -CommandFile "%JLINK_SCRIPT%"\n'
        "echo.\n"
        'echo Tip: Run "help.bat --flash" to flash directly ^(use --sn ^<SN^> or --reset-sn to change probe^).\n'
        "exit /b 0\n\n"
        ":do_flash\n"
        "shift\n"
        "call :parse_jlink_sn_args %1 %2 %3 %4 || exit /b 1\n"
        "call :load_jlink_sn\n"
        "call :resolve_jlink\n"
        "call :generate_jlink_script || exit /b 1\n"
        'if "%JLINK_BIN%"=="" (\n'
        '    for /d %%D in ("%ProgramFiles%\\SEGGER\\JLink*") do (\n'
        '        if exist "%%~fD\\JLink.exe" (\n'
        '            set "JLINK_BIN=%%~fD\\JLink.exe"\n'
        "            goto :do_flash_exec\n"
        "        )\n"
        "    )\n"
        '    for /d %%D in ("%ProgramFiles(x86)%\\SEGGER\\JLink*") do (\n'
        '        if exist "%%~fD\\JLink.exe" (\n'
        '            set "JLINK_BIN=%%~fD\\JLink.exe"\n'
        "            goto :do_flash_exec\n"
        "        )\n"
        "    )\n"
        ")\n"
        ":do_flash_exec\n"
        'if "%JLINK_BIN%"=="" (\n'
        "    echo [ERROR] JLink.exe not found. 1>&2\n"
        '    echo   Please configure via: mcx-cli init --jlink-path "C:\\Program Files\\SEGGER\\JLink\\JLink.exe" 1>&2\n'
        '    echo   Or run manually: %JLINK_SHOW% -device %JLINK_DEVICE% -if SWD -speed 4000 -autoconnect 1 %JLINK_DISP_SN_ARGS% -ExitOnError 1 -CommandFile "%JLINK_SCRIPT%" 1>&2\n'
        "    exit /b 1\n"
        ")\n"
        'if not exist "%JLINK_BIN%" (\n'
        "    echo [ERROR] Configured J-Link path not found: %JLINK_BIN% 1>&2\n"
        "    exit /b 1\n"
        ")\n"
        'if not "%JLINK_SN%"=="" (\n'
        '    echo ^>^>^> Flashing %JLINK_DEVICE% ^(S/N: %JLINK_SN%^) using "%JLINK_BIN%" ...\n'
        ") else (\n"
        '    echo ^>^>^> Flashing %JLINK_DEVICE% using "%JLINK_BIN%" ...\n'
        ")\n"
        'set "JLINK_LOG=%TEMP%\\mcx_jlink_%RANDOM%_%RANDOM%.log"\n'
        '"%JLINK_BIN%" -device %JLINK_DEVICE% -if SWD -speed 4000 -autoconnect 1 %JLINK_EXEC_SN_ARGS% -ExitOnError 1 -CommandFile "%JLINK_SCRIPT%" > "%JLINK_LOG%" 2>&1\n'
        'set "JLINK_RC=%errorlevel%"\n'
        'type "%JLINK_LOG%"\n'
        'if not "%JLINK_RC%"=="0" if "%SN_FROM_FILE%"=="1" (\n'
        '    findstr /i /c:"Firmware:" /c:"Connecting to J-Link via USB...O.K." "%JLINK_LOG%" >nul 2>&1\n'
        '    if errorlevel 1 call :fallback_retry_flash\n'
        ")\n"
        'if "%JLINK_RC%"=="0" (\n'
        '    set "DETECTED_SN="\n'
        '    for /f "tokens=2 delims=:" %%A in (\'findstr /r /c:"S/N: *[0-9]" /c:"Serial [Nn]umber: *[0-9]" "%JLINK_LOG%"\') do (\n'
        '        for /f "tokens=1" %%B in ("%%A") do set "DETECTED_SN=%%B"\n'
        "    )\n"
        "    call :save_jlink_after_flash\n"
        ")\n"
        'if exist "%JLINK_LOG%" del /f /q "%JLINK_LOG%" >nul 2>&1\n'
        "exit /b %JLINK_RC%\n\n"
        ":show_help\n"
        "where python >nul 2>&1\n"
        "if not errorlevel 1 (\n"
        "    python -X utf8 -c \"import sys; s=open(sys.argv[1], encoding='utf-8').read(); sys.stdout.write(s.split('::===MCX_HELP_BEGIN===\\n', 1)[1])\" \"%~f0\"\n"
        "    exit /b 0\n"
        ")\n"
        'set "MCX_HELP_BAT=%~f0"\n'
        'powershell -NoProfile -Command "[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false); $t=[IO.File]::ReadAllText($env:MCX_HELP_BAT,[Text.Encoding]::UTF8); $m=\'::===MCX_HELP_BEGIN===\'; $i=$t.IndexOf($m); if($i -ge 0){Write-Output ($t.Substring($i+$m.Length).TrimStart([char]13,[char]10))}"\n'
        "exit /b 0\n\n"
        "::===MCX_HELP_BEGIN===\n"
        + help_text
    )
    _write_crlf_text(out_dir / "help.bat", bat_body)


def write_help_md(
    out_dir: Path,
    sdk: SdkInfo,
    board: str,
    ex: ExampleInfo,
    export_type: str,
    jobs: int = DEFAULT_JOBS,
    jlink_path: Optional[Path] = None,
    flash: Optional[_FlashHelp] = None,
) -> None:
    """Generate help.md alongside help.bat/help.sh with copy-ready fenced code blocks."""
    assert sdk.mcuxsdk_dir is not None
    flash = flash or _flash_help(out_dir, sdk, board, ex, jlink_path)
    device_id = flash.device
    art = detect_artifact_names(out_dir, ex, export_type)
    helper = "help.bat" if IS_WINDOWS else "./help.sh"
    flash_commands = f"{helper} --jlink\n{helper} --flash\n" if device_id else ""
    default_jobs = max(1, jobs)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    core_disp = ex.core_id if ex.core_id else "single-core"
    core_flag = f" -- -Dcore_id={ex.core_id}" if ex.core_id else ""
    core_flag_gui = f" -Dcore_id={ex.core_id}" if ex.core_id else ""
    win_jlink = IS_WINDOWS or (is_wsl() and (not flash.executable or flash.executable.suffix.lower() == ".exe"))
    jlink_disp_cmd, _ = _resolve_jlink_cmd_spec(flash.executable or jlink_path, for_windows=win_jlink)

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
            "若尚未将 `%ARMGCC_DIR%\\bin` 加入系统 `Path`，可在当前终端临时注入（`help.bat` 在工具不在 `PATH` 时也会自动探测临时注入）：\n\n"
            "```powershell\n"
            f'$env:PATH = "{example_tc_win}\\bin;$env:PATH"\n'
            "```\n\n"
            "```bat\n"
            f'set "PATH={example_tc_win}\\bin;%PATH%"\n'
            "```\n\n"
            f"{build_block}\n"
        )

        tools_section = (
            "## 3. ELF 转换与 Flash / RAM 占用分析\n\n"
            "快捷命令：\n\n"
            "```bat\n"
            "help.bat --bin\n"
            "help.bat --size\n"
            f"{flash_commands}"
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
            "## 3. ELF 转换与 Flash / RAM 占用分析\n\n"
            "快捷命令：\n\n"
            "```bash\n"
            "./help.sh --bin\n"
            "./help.sh --size\n"
            f"{flash_commands}"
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
        flash_section = "## 4. 烧录\n\n未确认 J-Link 目标，已停用 `--jlink` 和 `--flash`。\n"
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
) -> None:
    flash = _flash_help(out_dir, sdk, board, ex, jlink_path)
    writer = write_help_bat if IS_WINDOWS else write_help_sh
    writer(out_dir, sdk, board, ex, export_type, jobs=jobs, jlink_path=jlink_path, flash=flash)
    write_help_md(out_dir, sdk, board, ex, export_type, jobs=jobs, jlink_path=jlink_path, flash=flash)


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
) -> None:
    """Initialize a Git repo in out_dir and create an initial baseline commit if none exists."""
    if shutil.which("git") is None:
        print("[警告] 未检测到 git，跳过 Git 初始化。")
        return

    if (out_dir / ".git").exists():
        print("[信息] 目标目录已存在 Git 仓库，跳过 git init 与自动提交（请使用 git status 查看变更）。")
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
    env = build_tool_env(jobs)
    out_dir.mkdir(parents=True, exist_ok=True)
    src_arg = ex.rel_path

    if export_type == "repo":
        write_build_scripts_for_repo_or_freestanding(out_dir, sdk, board, ex, "repo", jobs=jobs)
        write_vscode_compat_files(out_dir, sdk, board, ex, "repo")
        write_help_script(out_dir, sdk, board, ex, "repo", jobs=jobs, jlink_path=jlink_path)
        write_default_gitignore(out_dir)
        init_git_repo(out_dir, sdk, board, ex, "repo")
        return True

    if export_type == "freestanding":
        if any(out_dir.iterdir()):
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
        write_build_scripts_for_repo_or_freestanding(out_dir, sdk, board, ex, "freestanding", jobs=jobs)
        write_vscode_compat_files(out_dir, sdk, board, ex, "freestanding")
        write_help_script(out_dir, sdk, board, ex, "freestanding", jobs=jobs, jlink_path=jlink_path)
        write_default_gitignore(out_dir)
        init_git_repo(out_dir, sdk, board, ex, "freestanding")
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
            "debug",
            f"-o=-j{jobs}",
        ]
        if ex.core_id:
            west_argv.extend(["--", f"-Dcore_id={ex.core_id}"])

        print(f"\n>>> 在目标目录原地调用 west Python API 生成 standalone 工程 (并行度=-j{jobs}):")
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
        write_help_script(out_dir, sdk, board, ex, "standalone", jobs=jobs, jlink_path=jlink_path)
        write_default_gitignore(out_dir)
        init_git_repo(out_dir, sdk, board, ex, "standalone")
        return True

    print(f"[错误] 未知导出类型: {export_type}")
    return False


# ---------------------------------------------------------------------------
# Entrypoints
# ---------------------------------------------------------------------------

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

    # Non-interactive path via `mcx-cli init <dir1> [dir2 ...]`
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

        chosen_default = normalize_user_path(default_sdk) if default_sdk else None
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
        if chosen_default is None:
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


def _execute_export_with_summary(plan: ExportPlan, cfg: AppConfig) -> int:
    one_click_cmd = format_export_command(plan)
    print("\n>>> 一键导出指令:")
    print(f"  {one_click_cmd}\n")

    ok = execute_export(plan, jlink_path=cfg.jlink_path)
    if not ok:
        return 1

    help_file = "help.bat" if IS_WINDOWS else "help.sh"
    help_cmd = f'cd /d "{plan.out_dir}" && help.bat' if IS_WINDOWS else f'cd "{plan.out_dir}" && ./help.sh'
    print("\n" + "=" * 72)
    print("导出成功！")
    print(f"  工程目录 : {plan.out_dir}")
    print(f"  帮助脚本 : {plan.out_dir / help_file}")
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
            print("  (也可直接运行 help.bat --bin / help.bat --size，脚本会自动探测并临时注入)")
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
    )
    return _execute_export_with_summary(plan, cfg)


def run_self_check(jobs: Optional[int] = None, cfg: Optional[AppConfig] = None) -> int:
    cfg = cfg or load_config()
    eff_jobs = jobs if jobs is not None else cfg.default_jobs
    env = build_tool_env(eff_jobs)
    cfg_status = str(CONFIG_FILE) if cfg.from_file else f"{CONFIG_FILE} (未初始化，使用默认路径)"
    print(f"Config   : {cfg_status}")
    print(f"Theme    : {cfg.theme}{' (custom colors)' if cfg.colors else ''}")
    print(f"SDK paths: {', '.join(str(p) for p in cfg.sdk_search_paths)}")
    print(f"CPU cores: {os.cpu_count()} | CMAKE_BUILD_PARALLEL_LEVEL={env['CMAKE_BUILD_PARALLEL_LEVEL']}")
    print(f"ARMGCC_DIR: {env.get('ARMGCC_DIR', 'NOT FOUND')}")
    if IS_WINDOWS and "ARMGCC_DIR" not in env:
        print("  [提示] MCUXpresso Installer 不会自动配置 ARMGCC_DIR，请手动设置为 Arm GNU Toolchain 解压路径。")
    print(f"ninja: {shutil.which('ninja', path=env['PATH'])}")
    print(f"ruby : {shutil.which('ruby', path=env['PATH'])}")
    print(f"west : {get_west_version() or 'NOT FOUND'}")

    sdks = discover_sdks(cfg)
    print(f"Discovered {len(sdks)} SDKs:")
    for i, s in enumerate(sdks, 1):
        db = _existing_db_path(s)
        print(f"  {i}. {'[DEFAULT] ' if s.is_default else ''}{s.name} | {s.version} | boards={s.board_count} | sqlite={db if db else 'not-yet'}")

    kw47_sdk = next((s for s in sdks if "KW47-LOC" in s.name and not s.is_legacy), None)
    if kw47_sdk:
        t0 = time.monotonic()
        exs1 = scan_examples_for_board(kw47_sdk, kw47_sdk.boards[0])
        t1 = time.monotonic()
        exs2 = scan_examples_for_board(kw47_sdk, kw47_sdk.boards[0])
        t2 = time.monotonic()
        print(
            f"SQLite index check ({kw47_sdk.name}): first={len(exs1)} in {(t1 - t0)*1000:.1f} ms, "
            f"cached={len(exs2)} in {(t2 - t1)*1000:.2f} ms, db={_existing_db_path(kw47_sdk)}"
        )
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

    args = parser.parse_args()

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

    if args.command == "export":
        export_jobs = args.export_jobs if args.export_jobs is not None else args.jobs
        return run_export(
            board=args.board,
            example=args.example,
            sdk_arg=args.sdk,
            core_id=args.core,
            export_type=args.export_type,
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
