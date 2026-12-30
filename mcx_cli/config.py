"""User configuration (~/.mcx-cli/config.json) loading and atomic persistence."""

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from mcx_cli.models import (
    CONFIG_FILE,
    DEFAULT_EXAMPLE_DETAIL_LINES,
    DEFAULT_JOBS,
    DEFAULT_SDK_PATH,
    DEFAULT_THEME,
    MAX_EXAMPLE_DETAIL_LINES,
    MIN_EXAMPLE_DETAIL_LINES,
    SDKS_ROOT_PATH,
    VALID_COLOR_KEYS,
    VALID_THEMES,
    AppConfig,
)
from mcx_cli.utils import atomic_write_text, normalize_user_path


def load_config(config_file: Optional[Path] = None) -> AppConfig:
    """Load persisted config from ~/.mcx-cli/config.json, falling back to built-in defaults."""
    target_file = config_file if config_file is not None else CONFIG_FILE
    default_paths = [DEFAULT_SDK_PATH, SDKS_ROOT_PATH]
    if not target_file.is_file():
        return AppConfig(
            sdk_search_paths=default_paths,
            default_sdk=DEFAULT_SDK_PATH,
            default_jobs=DEFAULT_JOBS,
            from_file=False,
        )

    try:
        data = json.loads(target_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("config root must be a JSON object")
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        print(f"[警告] 读取配置文件失败 ({target_file}): {exc}，将使用内置默认路径。", file=sys.stderr)
        return AppConfig(
            sdk_search_paths=default_paths,
            default_sdk=DEFAULT_SDK_PATH,
            default_jobs=DEFAULT_JOBS,
            from_file=False,
        )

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

    default_jobs = DEFAULT_JOBS
    raw_jobs = data.get("default_jobs", DEFAULT_JOBS)
    if not isinstance(raw_jobs, bool):
        try:
            parsed_jobs = int(raw_jobs)
            if parsed_jobs >= 1:
                default_jobs = parsed_jobs
        except (ValueError, TypeError):
            pass

    raw_theme = data.get("theme", DEFAULT_THEME)
    theme = (
        raw_theme.strip().lower()
        if isinstance(raw_theme, str) and raw_theme.strip().lower() in VALID_THEMES
        else DEFAULT_THEME
    )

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


def save_config(cfg: AppConfig, config_file: Optional[Path] = None) -> Path:
    """Persist AppConfig atomically to ~/.mcx-cli/config.json."""
    target_file = config_file if config_file is not None else CONFIG_FILE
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
    atomic_write_text(
        target_file,
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        newline="\n",
    )
    return target_file
