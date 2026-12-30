"""Core constants and data models for mcx-cli."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from mcx_cli.utils import IS_WINDOWS

DEFAULT_SDK_PATH = Path("D:/NXP/mcuxpresso-sdk") if IS_WINDOWS else Path("/mnt/d/NXP/mcuxpresso-sdk")
SDKS_ROOT_PATH = Path("D:/NXP/SDKS") if IS_WINDOWS else Path("/mnt/d/NXP/SDKS")
FALLBACK_CACHE_DIR = Path.home() / ".cache" / "mcx-cli"
CONFIG_DIR = Path.home() / ".mcx-cli"
CONFIG_FILE = CONFIG_DIR / "config.json"
INDEX_FILENAME = ".mcx_cli_index.db"
INDEX_SCHEMA_VERSION = "2"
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
THEME_DESCRIPTIONS: Dict[str, str] = {
    "dark": "深色终端高对比度 (白字蓝底选中，默认推荐)",
    "auto": "深浅色终端通用反色 (A_REVERSE 自适应反显)",
    "light": "浅色/白色背景终端 (深蓝标题 + 白字蓝底选中)",
    "classic": "经典青色风格 (黑字青底，去除粗体避免发灰)",
}
EXPORT_TYPE_SUFFIX = {
    "repo": "rp",
    "freestanding": "fs",
    "standalone": "sta",
}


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
    build_config: str = "debug"


def default_export_dir(board: str, ex: ExampleInfo, export_type: str = "") -> Path:
    suffix = EXPORT_TYPE_SUFFIX.get(export_type, export_type)
    dir_name = f"{board}_{ex.name}_{suffix}" if suffix else f"{board}_{ex.name}"
    return Path.cwd() / dir_name
