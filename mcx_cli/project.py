"""Project metadata (.mcx-project.json) and SDK path management for exported projects."""

import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from mcx_cli.utils import atomic_write_text, wsl_to_win_path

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
        cur = (start_dir or Path.cwd()).resolve()
        has_legacy = any(
            (d / fname).is_file()
            for d in (cur, *cur.parents)
            for fname in ("help.md", "help.sh", "help.bat", "build_debug.sh", "build_debug.bat")
        )
        hint = "（如为旧版 mcx-cli 导出工程，请先运行: mcx-cli migrate）" if has_legacy else ""
        raise FileNotFoundError(
            f"当前目录不是 mcx-cli 导出的工程目录（未找到 .mcx-project.json）。{hint}"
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
    atomic_write_text(target, text, newline=newline, executable=executable)


def clean_project_build_dirs(project_root: Path) -> List[str]:
    """Remove generated build and build_* directories directly under project_root."""
    removed: List[str] = []
    if not project_root.is_dir():
        return removed
    candidates = [
        p
        for p in sorted(project_root.iterdir())
        if p.is_dir() and (p.name == "build" or p.name.startswith("build_"))
    ]
    for dpath in candidates:
        shutil.rmtree(dpath, ignore_errors=True)
        removed.append(dpath.name)
    return removed


def update_build_scripts_sdk(
    project_root: Path,
    new_sdk_root: Path,
    new_mcuxsdk_dir: Path,
    win_mcuxsdk_dir: str,
) -> List[Path]:
    """Update SDK paths in build_*.sh and build_*.bat if present."""
    updated: List[Path] = []

    for build_sh in sorted(project_root.glob("build_*.sh")):
        if not build_sh.is_file():
            continue
        orig_lines = build_sh.read_text(encoding="utf-8", errors="ignore").splitlines()
        new_lines: List[str] = []
        changed = False
        for line in orig_lines:
            if line.startswith("SDK_ROOT="):
                repl = f'SDK_ROOT="{new_sdk_root}"'
                changed = changed or (line != repl)
                new_lines.append(repl)
            elif line.startswith("SDK_DIR="):
                repl = f'SDK_DIR="{new_mcuxsdk_dir}"'
                changed = changed or (line != repl)
                new_lines.append(repl)
            else:
                new_lines.append(line)
        if changed:
            body_sh = "\n".join(new_lines) + "\n"
            _atomic_write_text(build_sh, body_sh, newline="\n", executable=True)
            updated.append(build_sh)

    for build_bat in sorted(project_root.glob("build_*.bat")):
        if not build_bat.is_file():
            continue
        orig_lines = build_bat.read_text(encoding="utf-8", errors="ignore").splitlines()
        new_bat_lines: List[str] = []
        changed = False
        for line in orig_lines:
            if re.match(r'^set\s+"?SDK_DIR=', line, flags=re.IGNORECASE):
                repl = f'set "SDK_DIR={win_mcuxsdk_dir}"'
                changed = changed or (line != repl)
                new_bat_lines.append(repl)
            else:
                new_bat_lines.append(line)
        if changed:
            body_bat = "\n".join(new_bat_lines) + "\n"
            _atomic_write_text(build_bat, body_bat, newline="\r\n", executable=False)
            updated.append(build_bat)

    return updated


def update_ide_configs_sdk(
    project_root: Path,
    meta: ProjectMeta,
    new_sdk_root: Path,
    new_mcuxsdk_dir: Path,
) -> List[Path]:
    """Synchronize SDK paths inside CMakePresets.json, mcux_include.json, and .vscode/*.json."""
    if meta.export_type == "standalone":
        return []

    updated: List[Path] = []
    win_sdk_root_bs = wsl_to_win_path(new_sdk_root, "\\")
    win_mcux_fs = wsl_to_win_path(new_mcuxsdk_dir, "/")

    def _update_json_file(target: Path, mutator) -> None:
        if not target.is_file():
            return
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return
        if mutator(data):
            _atomic_write_text(
                target,
                json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                newline="\n",
            )
            updated.append(target)

    def _mutate_presets(data: dict) -> bool:
        changed = False
        new_tc = f"{win_mcux_fs}/cmake/toolchain/toolchain.cmake"
        cfg_presets = data.get("configurePresets")
        if isinstance(cfg_presets, list):
            for preset in cfg_presets:
                if not isinstance(preset, dict):
                    continue
                tc = preset.get("toolchainFile")
                if isinstance(tc, str) and not tc.startswith("${fileDir}") and tc != new_tc:
                    preset["toolchainFile"] = new_tc
                    changed = True
        return changed

    def _mutate_include(data: dict) -> bool:
        changed = False
        cfg_presets = data.get("configurePresets")
        if isinstance(cfg_presets, list):
            for preset in cfg_presets:
                if not isinstance(preset, dict):
                    continue
                env_map = preset.get("environment")
                if isinstance(env_map, dict) and "SdkRootDirPath" in env_map:
                    if env_map["SdkRootDirPath"] != win_mcux_fs:
                        env_map["SdkRootDirPath"] = win_mcux_fs
                        changed = True
        return changed

    def _mutate_mcux_tools(data: dict) -> bool:
        sdk_obj = data.get("sdk")
        if isinstance(sdk_obj, dict) and sdk_obj.get("path") != win_sdk_root_bs:
            sdk_obj["path"] = win_sdk_root_bs
            return True
        return False

    def _mutate_vscode_settings(data: dict) -> bool:
        if meta.export_type != "repo" or not meta.example_rel_path:
            return False
        rel_clean = meta.example_rel_path.replace("\\", "/").strip("/")
        new_src = f"{win_mcux_fs}/{rel_clean}"
        cur_src = data.get("cmake.sourceDirectory")
        if isinstance(cur_src, str) and cur_src != "${workspaceFolder}" and cur_src != new_src:
            data["cmake.sourceDirectory"] = new_src
            return True
        return False

    _update_json_file(project_root / "CMakePresets.json", _mutate_presets)
    _update_json_file(project_root / "mcux_include.json", _mutate_include)
    _update_json_file(project_root / ".vscode" / "mcuxpresso-tools.json", _mutate_mcux_tools)
    _update_json_file(project_root / ".vscode" / "settings.json", _mutate_vscode_settings)
    return updated


def _basename_any(path_str: str) -> str:
    s = path_str.strip().replace("\\", "/")
    return s.rsplit("/", 1)[-1] if s else ""


def _infer_default_build_config(project_dir: Path) -> str:
    for cfg in ("debug", "release"):
        if (project_dir / f"build_{cfg}.sh").is_file() or (project_dir / f"build_{cfg}.bat").is_file():
            return cfg
    for ext in ("sh", "bat"):
        for p in sorted(project_dir.glob(f"build_*.{ext}")):
            stem = p.stem[len("build_") :]
            if stem and stem != "all":
                return stem
    return "debug"


def infer_legacy_project_meta(
    project_dir: Path,
    sdk_override: Optional[Path] = None,
    default_jobs: int = 10,
) -> ProjectMeta:
    """Infer ProjectMeta from legacy help.md / help.sh / help.bat / build_debug.* / CMakeLists.txt."""
    root = project_dir.resolve()
    board = ""
    core_id = ""
    example_name = ""
    example_rel_path = ""
    export_type = ""
    sdk_name = ""
    sdk_version = ""
    sdk_path = ""
    sdk_mcuxsdk_dir = ""
    elf_name = ""
    bin_name = ""
    jlink_device = ""
    jobs = max(1, default_jobs)

    # 1. Parse help.md if available
    help_md = root / "help.md"
    if help_md.is_file():
        md_txt = help_md.read_text(encoding="utf-8", errors="ignore")
        m_sdk = re.search(r"\|\s*\*\*SDK\*\*\s*\|\s*`([^`]+)`\s*(?:\(([^)]+)\))?", md_txt)
        if m_sdk:
            sdk_name = m_sdk.group(1).strip()
            if m_sdk.group(2):
                sdk_version = m_sdk.group(2).strip()
        m_sdkp = re.search(r"\|\s*\*\*SDK 路径\*\*\s*\|\s*`([^`]+)`", md_txt)
        if m_sdkp:
            sdk_path = m_sdkp.group(1).strip()
        m_brd = re.search(r"\|\s*\*\*Board\*\*\s*\|\s*`([^`]+)`\s*(?:\(`([^`]+)`\))?", md_txt)
        if m_brd:
            board = m_brd.group(1).strip()
            if m_brd.group(2) and m_brd.group(2).strip() != "single-core":
                core_id = m_brd.group(2).strip()
        m_ex = re.search(r"\|\s*\*\*Example\*\*\s*\|\s*`([^`]+)`\s*(?:\(`([^`]+)`\))?", md_txt)
        if m_ex:
            example_name = m_ex.group(1).strip()
            if m_ex.group(2):
                example_rel_path = m_ex.group(2).strip().replace("\\", "/")
        m_typ = re.search(r"\|\s*\*\*导出模式\*\*\s*\|\s*`([^`]+)`", md_txt)
        if m_typ:
            export_type = m_typ.group(1).strip()
        m_elf = re.search(r"\|\s*\*\*预期 ELF[^|]*\*\*\s*\|\s*`([^`]+)`", md_txt)
        if m_elf:
            elf_name = _basename_any(m_elf.group(1))
        m_bin = re.search(r"\|\s*\*\*预期 BIN[^|]*\*\*\s*\|\s*`([^`]+)`", md_txt)
        if m_bin:
            bin_name = _basename_any(m_bin.group(1))
        m_jdev = re.search(r"##\s*4\.\s*J-Link\s*烧录（目标设备\s*`([^`]+)`）", md_txt)
        if m_jdev:
            jlink_device = m_jdev.group(1).strip()

    # 2. Parse legacy help.sh / help.bat
    for helper_name in ("help.sh", "help.bat"):
        hpath = root / helper_name
        if not hpath.is_file():
            continue
        htxt = hpath.read_text(encoding="utf-8", errors="ignore")
        if not jlink_device:
            mj = re.search(r'(?m)^(?:set\s+")?JLINK_DEVICE="([^"\r\n]+)"', htxt)
            if not mj:
                mj = re.search(r'(?m)^set\s+"JLINK_DEVICE=([^"\r\n]+)"', htxt)
            if mj:
                jlink_device = mj.group(1).strip()
        if not elf_name:
            me = re.search(r'(?m)^(?:set\s+"?)?DEFAULT_ELF=(?:"?)([^"\r\n]+)', htxt)
            if me:
                elf_name = _basename_any(me.group(1))
        if not bin_name:
            mb = re.search(r'(?m)^(?:set\s+"?)?DEFAULT_BIN=(?:"?)([^"\r\n]+)', htxt)
            if mb:
                bin_name = _basename_any(mb.group(1))
        if not sdk_name:
            ms = re.search(r"(?m)^\s*SDK\s*:\s*([^\s(]+)(?:\s*\(([^)]+)\))?", htxt)
            if ms:
                sdk_name = ms.group(1).strip()
                if ms.group(2) and not sdk_version:
                    sdk_version = ms.group(2).strip()
        if not sdk_path:
            msp = re.search(r"(?m)^\s*SDK 路径\s*:\s*(.+)$", htxt)
            if msp:
                sdk_path = msp.group(1).strip()
        if not board:
            mbd = re.search(r"(?m)^\s*Board\s*:\s*([^\s(]+)(?:\s*\(core_id=([^)]+)\))?", htxt)
            if mbd:
                board = mbd.group(1).strip()
                if mbd.group(2) and not core_id:
                    core_id = mbd.group(2).strip()
        if not example_name:
            mex = re.search(r"(?m)^\s*Example\s*:\s*([^\s(]+)(?:\s*\(([^)]+)\))?", htxt)
            if mex:
                example_name = mex.group(1).strip()
                if mex.group(2) and not example_rel_path:
                    example_rel_path = mex.group(2).strip().replace("\\", "/")
        if not export_type:
            mty = re.search(r"(?m)^\s*导出模式\s*:\s*(\S+)", htxt)
            if mty:
                export_type = mty.group(1).strip()

    # 3. Parse build_debug.sh / build_debug.bat
    for bname in ("build_debug.sh", "build_debug.bat"):
        bpath = root / bname
        if not bpath.is_file():
            continue
        btxt = bpath.read_text(encoding="utf-8", errors="ignore")
        if not sdk_path:
            mr = re.search(r'(?m)^SDK_ROOT="([^"\r\n]+)"', btxt)
            if mr:
                sdk_path = mr.group(1).strip()
        if not sdk_mcuxsdk_dir:
            md = re.search(r'(?m)^(?:set\s+")?SDK_DIR="([^"\r\n]+)"', btxt)
            if not md:
                md = re.search(r'(?m)^set\s+"SDK_DIR=([^"\r\n]+)"', btxt)
            if md:
                sdk_mcuxsdk_dir = md.group(1).strip()
        if not board:
            mb = re.search(r'(?m)^(?:set\s+")?BOARD="([^"\r\n]+)"', btxt)
            if not mb:
                mb = re.search(r'(?m)^set\s+"BOARD=([^"\r\n]+)"', btxt)
            if mb:
                board = mb.group(1).strip()
        if not core_id:
            mc = re.search(r'(?m)^CORE_ID="([^"\r\n]*)"', btxt)
            if mc:
                core_id = mc.group(1).strip()
            else:
                mcd = re.search(r"-Dcore_id=([A-Za-z0-9_]+)", btxt)
                if mcd:
                    core_id = mcd.group(1).strip()
        if not example_rel_path:
            mrel = re.search(r'\$\{SDK_DIR\}/([^\s"]+)', btxt) or re.search(r'%SDK_DIR%\\([^\s"]+)', btxt)
            if mrel:
                example_rel_path = mrel.group(1).strip().replace("\\", "/")
        mj = re.search(r'MCX_CLI_JOBS:-(\d+)', btxt) or re.search(r'(?m)^set\s+"JOBS=(\d+)"', btxt)
        if mj:
            jobs = max(1, int(mj.group(1)))

    # 4. Fallback from CMakeLists.txt & directory name
    cmake_file = root / "CMakeLists.txt"
    proj_token = ""
    if cmake_file.is_file():
        ctxt = cmake_file.read_text(encoding="utf-8", errors="ignore")
        mp = re.search(r"(?i)set\s*\(\s*MCUX_SDK_PROJECT_NAME\s+([A-Za-z0-9_.-]+)", ctxt)
        if not mp:
            mp = re.search(r"(?i)^\s*project\s*\(\s*([A-Za-z0-9_.-]+)", ctxt, re.MULTILINE)
        if mp:
            proj_token = mp.group(1).strip()
            if not example_name:
                example_name = proj_token

    if not export_type:
        dname = root.name.lower()
        if dname.endswith("_sta"):
            export_type = "standalone"
        elif dname.endswith("_fs"):
            export_type = "freestanding"
        elif dname.endswith("_rp"):
            export_type = "repo"
        elif cmake_file.is_file() and not sdk_mcuxsdk_dir:
            export_type = "standalone"
        else:
            export_type = "repo"

    if not elf_name:
        base = proj_token or example_name or root.name
        elf_name = f"{base}.elf"
    srec_name = f"{Path(elf_name).stem}.srec" if elf_name else ""
    if not bin_name and elf_name:
        bin_name = f"{Path(elf_name).stem}.bin"

    # Resolve/override SDK paths
    if sdk_override is not None:
        new_root, new_mcux = resolve_sdk_paths(sdk_override)
        sdk_path = str(new_root)
        sdk_mcuxsdk_dir = str(new_mcux)
        if not sdk_name:
            sdk_name = new_root.name
    else:
        if sdk_path and not sdk_mcuxsdk_dir:
            cand = Path(sdk_path) / "mcuxsdk"
            if cand.is_dir():
                sdk_mcuxsdk_dir = str(cand)
        elif sdk_mcuxsdk_dir and not sdk_path:
            sdk_path = str(Path(sdk_mcuxsdk_dir).parent)

    return ProjectMeta(
        root=root,
        export_type=export_type,
        board=board,
        core_id=core_id,
        example_name=example_name,
        example_rel_path=example_rel_path,
        sdk_name=sdk_name,
        sdk_version=sdk_version,
        sdk_path=sdk_path,
        sdk_mcuxsdk_dir=sdk_mcuxsdk_dir,
        elf_name=elf_name,
        bin_name=bin_name,
        srec_name=srec_name,
        jlink_device=jlink_device,
        default_jobs=jobs,
        default_build_config=_infer_default_build_config(root),
        created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )


def migrate_project_dir(
    project_dir: Path,
    sdk_override: Optional[Path] = None,
    force: bool = False,
    clean_legacy: bool = False,
    default_jobs: int = 10,
) -> Tuple[ProjectMeta, bool, List[Path]]:
    """Generate .mcx-project.json for a legacy mcx-cli project directory."""
    if not project_dir.is_dir():
        raise FileNotFoundError(f"目录不存在: {project_dir}")

    root = project_dir.resolve()
    markers = ("help.md", "help.sh", "help.bat", "build_debug.sh", "build_debug.bat", "CMakeLists.txt")
    if not any((root / m).is_file() for m in markers):
        raise ValueError(
            f"目录 {root} 不包含 help.md / build_debug.* / CMakeLists.txt，无法识别为 mcx-cli 导出工程。"
        )

    meta_file = root / PROJECT_META_FILENAME
    if meta_file.is_file() and not force:
        return load_project_meta(root), False, []

    meta = infer_legacy_project_meta(root, sdk_override=sdk_override, default_jobs=default_jobs)
    write_project_meta(root, meta)

    if sdk_override is not None and meta.export_type != "standalone" and meta.sdk_path and meta.sdk_mcuxsdk_dir:
        new_root = Path(meta.sdk_path)
        new_mcux = Path(meta.sdk_mcuxsdk_dir)
        win_mcux = wsl_to_win_path(new_mcux, "\\")
        update_build_scripts_sdk(root, new_root, new_mcux, win_mcux)
        update_ide_configs_sdk(root, meta, new_root, new_mcux)
        clean_project_build_dirs(root)

    removed: List[Path] = []
    if clean_legacy:
        for legacy in ("help.sh", "help.bat"):
            lp = root / legacy
            if lp.is_file():
                lp.unlink()
                removed.append(lp)

    return meta, True, removed
