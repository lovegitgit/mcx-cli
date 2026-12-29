"""Project metadata (.mcx-project.json) and SDK path management for exported projects."""

import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

PROJECT_META_FILENAME = ".mcx-project.json"
PROJECT_SCHEMA_VERSION = 1


@dataclass
class ProjectMeta:
    """Metadata describing an exported MCUXpresso project directory."""

    root: Path
    schema_version: int = PROJECT_SCHEMA_VERSION
    export_type: str = "standalone"
    board: str = ""
    core_id: str = ""
    example_name: str = ""
    example_rel_path: str = ""
    sdk_name: str = ""
    sdk_version: str = ""
    sdk_path: str = ""
    sdk_mcuxsdk_dir: str = ""
    elf_name: str = ""
    bin_name: str = ""
    srec_name: str = ""
    jlink_device: str = ""
    jlink_interface: str = "SWD"
    jlink_speed: int = 4000
    notes: List[str] = field(default_factory=list)
    default_jobs: int = 8
    default_build_config: str = "debug"
    created_at: str = ""


def _meta_to_dict(meta: ProjectMeta) -> Dict[str, object]:
    return {
        "schema_version": meta.schema_version,
        "export_type": meta.export_type,
        "board": meta.board,
        "core_id": meta.core_id,
        "example": {
            "name": meta.example_name,
            "rel_path": meta.example_rel_path,
        },
        "sdk": {
            "name": meta.sdk_name,
            "version": meta.sdk_version,
            "path": meta.sdk_path,
            "mcuxsdk_dir": meta.sdk_mcuxsdk_dir,
        },
        "artifacts": {
            "elf_name": meta.elf_name,
            "bin_name": meta.bin_name,
            "srec_name": meta.srec_name,
        },
        "jlink": {
            "device": meta.jlink_device,
            "interface": meta.jlink_interface,
            "speed": meta.jlink_speed,
        },
        "notes": list(meta.notes),
        "default_jobs": meta.default_jobs,
        "default_build_config": meta.default_build_config,
        "created_at": meta.created_at,
    }


def write_project_meta(out_dir: Path, meta: ProjectMeta) -> Path:
    """Write .mcx-project.json cleanly with UTF-8 and LF line endings."""
    out_path = out_dir / PROJECT_META_FILENAME
    payload = json.dumps(_meta_to_dict(meta), indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".mcx-proj-", dir=str(out_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(payload)
        os.replace(tmp_path, out_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return out_path


def find_project_root(start_dir: Optional[Path] = None) -> Optional[Path]:
    """Walk upward from start_dir (or cwd) to locate .mcx-project.json."""
    cur = (start_dir or Path.cwd()).resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / PROJECT_META_FILENAME).is_file():
            return candidate
    return None


def load_project_meta(start_dir: Optional[Path] = None) -> ProjectMeta:
    """Load and parse .mcx-project.json from the current or enclosing project directory."""
    root = find_project_root(start_dir)
    if root is None:
        raise FileNotFoundError(
            "当前目录不是 mcx-cli 导出的工程目录（未找到 .mcx-project.json）。"
        )
    meta_file = root / PROJECT_META_FILENAME
    raw = json.loads(meta_file.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"无效的工程元数据文件: {meta_file}")

    example = raw.get("example") if isinstance(raw.get("example"), dict) else {}
    sdk = raw.get("sdk") if isinstance(raw.get("sdk"), dict) else {}
    artifacts = raw.get("artifacts") if isinstance(raw.get("artifacts"), dict) else {}
    jlink = raw.get("jlink") if isinstance(raw.get("jlink"), dict) else {}
    raw_notes = raw.get("notes")
    notes = [str(n) for n in raw_notes] if isinstance(raw_notes, list) else []

    raw_jobs = raw.get("default_jobs", 8)
    default_jobs = int(raw_jobs) if isinstance(raw_jobs, int) and raw_jobs >= 1 else 8
    raw_speed = jlink.get("speed", 4000)
    speed = int(raw_speed) if isinstance(raw_speed, int) and raw_speed > 0 else 4000

    return ProjectMeta(
        root=root,
        schema_version=int(raw.get("schema_version", PROJECT_SCHEMA_VERSION)),
        export_type=str(raw.get("export_type", "standalone")),
        board=str(raw.get("board", "")),
        core_id=str(raw.get("core_id", "")),
        example_name=str(example.get("name", "")),
        example_rel_path=str(example.get("rel_path", "")),
        sdk_name=str(sdk.get("name", "")),
        sdk_version=str(sdk.get("version", "")),
        sdk_path=str(sdk.get("path", "")),
        sdk_mcuxsdk_dir=str(sdk.get("mcuxsdk_dir", "")),
        elf_name=str(artifacts.get("elf_name", "")),
        bin_name=str(artifacts.get("bin_name", "")),
        srec_name=str(artifacts.get("srec_name", "")),
        jlink_device=str(jlink.get("device", "")),
        jlink_interface=str(jlink.get("interface", "SWD")),
        jlink_speed=speed,
        notes=notes,
        default_jobs=default_jobs,
        default_build_config=str(raw.get("default_build_config", "debug") or "debug"),
        created_at=str(raw.get("created_at", "")),
    )


def resolve_sdk_paths(raw_dir: Path) -> Tuple[Path, Path]:
    """Resolve an SDK root directory or mcuxsdk directory into (sdk_root, mcuxsdk_dir)."""
    if not raw_dir.is_dir():
        raise FileNotFoundError(f"目录不存在: {raw_dir}")
    new_input = raw_dir.resolve()
    if (new_input / "mcuxsdk").is_dir():
        return new_input, new_input / "mcuxsdk"
    if (new_input / "examples").is_dir() or new_input.name.lower() == "mcuxsdk":
        return new_input.parent, new_input
    raise ValueError(
        f"未在 {new_input} 中检测到 mcuxsdk 或 examples 目录，请传入 SDK 根目录或 mcuxsdk 目录。"
    )


def _atomic_write_text(target: Path, text: str, newline: str, executable: bool = False) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}-", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as f:
            f.write(text)
        if executable:
            os.chmod(tmp_path, 0o755)
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def update_build_scripts_sdk(
    project_root: Path,
    new_sdk_root: Path,
    new_mcuxsdk_dir: Path,
    win_mcuxsdk_dir: str,
) -> List[Path]:
    """Update SDK paths in build_debug.sh and build_debug.bat if present."""
    updated: List[Path] = []

    build_sh = project_root / "build_debug.sh"
    if build_sh.is_file():
        orig_lines = build_sh.read_text(encoding="utf-8", errors="ignore").splitlines()
        new_lines: List[str] = []
        for line in orig_lines:
            if line.startswith("SDK_ROOT="):
                new_lines.append(f'SDK_ROOT="{new_sdk_root}"')
            elif line.startswith("SDK_DIR="):
                new_lines.append(f'SDK_DIR="{new_mcuxsdk_dir}"')
            else:
                new_lines.append(line)
        body_sh = "\n".join(new_lines) + "\n"
        _atomic_write_text(build_sh, body_sh, newline="\n", executable=True)
        updated.append(build_sh)

    build_bat = project_root / "build_debug.bat"
    if build_bat.is_file():
        orig_lines = build_bat.read_text(encoding="utf-8", errors="ignore").splitlines()
        new_bat_lines: List[str] = []
        for line in orig_lines:
            if re.match(r'^set\s+"?SDK_DIR=', line, flags=re.IGNORECASE):
                new_bat_lines.append(f'set "SDK_DIR={win_mcuxsdk_dir}"')
            else:
                new_bat_lines.append(line)
        body_bat = "\n".join(new_bat_lines) + "\n"
        _atomic_write_text(build_bat, body_bat, newline="\r\n", executable=False)
        updated.append(build_bat)

    return updated
