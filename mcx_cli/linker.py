"""Linker script (.ld) parser, SDK hardware constraint checker, and safe layout editor."""

import os
import re
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import yaml

from mcx_cli.project import ProjectMeta

SYMBOLIC_LEN = -1


@dataclass
class MemoryBlock:
    """Physical memory block declared by chip.yml or features header."""

    id: str
    name: str
    addr: int
    size: int
    mem_type: str  # "Flash" | "RAM" | ...
    access: str    # "RO" | "RW"

    @property
    def end(self) -> int:
        return self.addr + self.size


@dataclass
class MemoryRegion:
    """Logical MEMORY region inside a GNU ld linker script."""

    name: str
    attr: str
    origin: int
    length: int  # SYMBOLIC_LEN (-1) when symbolic/non-numeric
    origin_expr: str = ""
    length_expr: str = ""
    editable: bool = True
    modified: bool = False
    raw_line: str = ""
    mem_line_idx: Optional[int] = None
    initial_out_of_chip: bool = False

    @property
    def end(self) -> int:
        if self.length < 0:
            return self.origin
        return self.origin + self.length


@dataclass
class LinkerSymbol:
    """Numeric linker symbol such as HEAP_SIZE or STACK_SIZE."""

    name: str
    value: int
    raw_line: str
    edited: bool = False


@dataclass
class ValidationIssue:
    """Layout constraint violation or warning."""

    severity: str  # "error" | "warning"
    code: str
    message: str
    regions: List[str] = field(default_factory=list)


@dataclass
class HardwareConstraints:
    """Device-level physical Flash/RAM constraints extracted from SDK."""

    device_name: str
    blocks: List[MemoryBlock] = field(default_factory=list)
    flash_sector_size: int = 0
    source: str = ""


@dataclass
class LinkerDocument:
    """Parsed GNU ld linker script document."""

    path: Path
    raw_text: str
    is_readonly: bool
    readonly_reason: str
    has_preprocessor: bool
    regions: List[MemoryRegion]
    symbols: Dict[str, LinkerSymbol]
    referenced_regions: Set[str]
    memory_span: Optional[Tuple[int, int]]
    eval_symbols: Dict[str, int] = field(default_factory=dict)
    newline: str = "\n"
    has_bom: bool = False
    memory_raw_lines: List[str] = field(default_factory=list)
    memory_region_line_indices: Set[int] = field(default_factory=set)
    build_config: Optional[str] = None


def parse_size_or_addr(text: str) -> int:
    """Parse hex, decimal, or K/M-suffixed size/address string into non-negative byte integer."""
    s = text.strip()
    if not s:
        raise ValueError("数值不能为空")
    s_clean = s.rstrip("uUlL")
    m = re.fullmatch(r"(0[xX][0-9a-fA-F]+|\d+(?:\.\d+)?)\s*(K|KB|M|MB)?", s_clean, re.IGNORECASE)
    if not m:
        raise ValueError(f"无法解析地址或大小: {text!r} (支持 0x... / 十进制 / 64K / 1M)")
    num_str, unit = m.group(1), (m.group(2) or "").upper()
    if unit in ("K", "KB"):
        mult = 1024
    elif unit in ("M", "MB"):
        mult = 1024 * 1024
    else:
        mult = 1

    if num_str.lower().startswith("0x"):
        val = int(num_str, 16) * mult
    elif "." in num_str:
        if mult == 1:
            raise ValueError(f"字节数不支持小数: {text!r}")
        val = int(round(float(num_str) * mult))
    else:
        val = int(num_str, 10) * mult
    if val < 0:
        raise ValueError(f"地址或大小不能为负数: {text!r}")
    return val


def format_size_human(size: int) -> str:
    """Format byte size cleanly as B / KB / MB."""
    if size < 0:
        return "symbolic"
    if size >= 1024 * 1024 and size % (1024 * 1024) == 0:
        return f"{size // (1024 * 1024)} MB"
    if size >= 1024 and size % 1024 == 0:
        return f"{size // 1024} KB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} B"


def _mask_c_comments(text: str) -> str:
    """Replace C block/line comments with spaces while keeping newlines and string indices aligned."""
    out: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "*":
            out.append("  ")
            i += 2
            while i < n:
                if text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    out.append("  ")
                    i += 2
                    break
                out.append("\n" if text[i] == "\n" else " ")
                i += 1
        elif ch == "/" and nxt == "/":
            out.append("  ")
            i += 2
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _find_block_span(masked: str, kw_pattern: str) -> Optional[Tuple[int, int]]:
    """Find character span (inside '{' to matching '}') for MEMORY or SECTIONS."""
    m = re.search(kw_pattern, masked, re.IGNORECASE)
    if not m:
        return None
    open_idx = masked.find("{", m.end() - 1)
    if open_idx < 0:
        return None
    depth = 1
    i = open_idx + 1
    n = len(masked)
    while i < n and depth > 0:
        if masked[i] == "{":
            depth += 1
        elif masked[i] == "}":
            depth -= 1
            if depth == 0:
                return open_idx + 1, i
        i += 1
    return None


def _parse_yaml_int(val: object) -> Optional[int]:
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        try:
            return parse_size_or_addr(val)
        except ValueError:
            return None
    return None


def _resolve_device_dir(meta: ProjectMeta) -> Tuple[str, Optional[Path]]:
    """Locate SDK or standalone device directory containing chip.yml / *_features.h."""
    device = ""
    sdk_dir = Path(meta.sdk_mcuxsdk_dir) if meta.sdk_mcuxsdk_dir else None
    if sdk_dir and sdk_dir.is_dir() and meta.board:
        board_dir = sdk_dir / "examples" / "_boards" / meta.board
        var_cmake = board_dir / "variable.cmake"
        if var_cmake.is_file():
            try:
                vtxt = var_cmake.read_text(encoding="utf-8", errors="ignore")
                dm = re.search(r"mcux_set_variable\s*\(\s*device\s+([A-Za-z0-9_]+)\s*\)", vtxt)
                if dm:
                    device = dm.group(1)
                inc = re.search(
                    r"(?m)^\s*include\s*\(\s*\$\{SdkRootDirPath\}/devices/(\w[\w.]*)/"
                    r"([\w.]+|\$\{soc_series\})/\$\{device\}/variable\.cmake",
                    vtxt,
                )
                if device and inc:
                    family, series = inc.groups()
                    if series == "${soc_series}":
                        sm = re.search(r"mcux_set_variable\s*\(\s*soc_series\s+([\w.]+)\s*\)", vtxt)
                        series = sm.group(1) if sm else ""
                    if family and series:
                        cand = sdk_dir / "devices" / family / series / device
                        if cand.is_dir():
                            return device, cand
            except OSError:
                pass

        if device:
            for hit in (sdk_dir / "devices").rglob(f"{device}/chip.yml"):
                return device, hit.parent

    if not device and meta.jlink_device:
        device = meta.jlink_device.split("_", 1)[0]
    if sdk_dir and (sdk_dir / "devices").is_dir() and device:
        for hit in (sdk_dir / "devices").rglob("chip.yml"):
            if hit.parent.name.lower() == device.lower() or device.lower().startswith(hit.parent.name.lower()):
                return hit.parent.name, hit.parent

    local_devs = meta.root / "devices"
    if local_devs.is_dir():
        for hdr in local_devs.rglob("*_features.h"):
            return device or hdr.parent.name, hdr.parent
    return device or meta.board, None


def _parse_features_header(features_path: Path) -> Tuple[int, List[MemoryBlock]]:
    """Extract flash sector size and optional PFLASH/RF_FLASH blocks from *_features.h."""
    try:
        txt = features_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return 0, []

    def _find_define_int(macro: str) -> Optional[int]:
        m = re.search(rf"(?m)^\s*#define\s+{macro}\s+\(([^)]+)\)", txt)
        if not m:
            m = re.search(rf"(?m)^\s*#define\s+{macro}\s+([^\s/]+)", txt)
        if not m:
            return None
        try:
            return parse_size_or_addr(m.group(1))
        except ValueError:
            return None

    sector_size = _find_define_int("FSL_FEATURE_FLASH_PFLASH_SECTOR_SIZE") or 0
    extra_blocks: List[MemoryBlock] = []
    for prefix, bid in (
        ("FSL_FEATURE_FLASH_PFLASH", "PROGRAM_FLASH"),
        ("FSL_FEATURE_RF_FLASH_PFLASH", "RF_FLASH"),
    ):
        start = _find_define_int(f"{prefix}_START_ADDRESS")
        bsize = _find_define_int(f"{prefix}_BLOCK_SIZE")
        cnt = _find_define_int(f"{prefix}_BLOCK_COUNT") or 1
        if start is not None and bsize is not None and bsize > 0:
            extra_blocks.append(
                MemoryBlock(
                    id=bid,
                    name=bid,
                    addr=start,
                    size=bsize * max(1, cnt),
                    mem_type="Flash",
                    access="RO",
                )
            )
    return sector_size, extra_blocks


def load_hardware_constraints(meta: ProjectMeta) -> HardwareConstraints:
    """Load physical Flash/RAM memory blocks and sector alignment constraints from SDK."""
    device_name, dev_dir = _resolve_device_dir(meta)
    blocks: List[MemoryBlock] = []
    sector_size = 0
    source_parts: List[str] = []

    if dev_dir and (dev_dir / "chip.yml").is_file():
        chip_yml = dev_dir / "chip.yml"
        source_parts.append(str(chip_yml))
        try:
            data = yaml.safe_load(chip_yml.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            data = None
        if isinstance(data, dict):
            hw_data = data.get("device.hardware_data")
            contents = hw_data.get("contents") if isinstance(hw_data, dict) else None
            devices = contents.get("devices") if isinstance(contents, dict) else None
            if isinstance(devices, list):
                for dev in devices:
                    if not isinstance(dev, dict):
                        continue
                    mem = dev.get("memory")
                    mblocks = mem.get("memoryBlock") if isinstance(mem, dict) else None
                    if not isinstance(mblocks, list):
                        continue
                    for mb in mblocks:
                        if not isinstance(mb, dict):
                            continue
                        addr = _parse_yaml_int(mb.get("addr"))
                        size = _parse_yaml_int(mb.get("size"))
                        if addr is None or size is None or size <= 0:
                            continue
                        blocks.append(
                            MemoryBlock(
                                id=str(mb.get("id") or mb.get("name") or "MEM"),
                                name=str(mb.get("name") or mb.get("id") or "MEM"),
                                addr=addr,
                                size=size,
                                mem_type=str(mb.get("type") or "RAM"),
                                access=str(mb.get("access") or "RW").upper(),
                            )
                        )
                    if blocks:
                        break

    if dev_dir:
        hdrs = sorted(dev_dir.glob("*_features.h"))
        core_hdrs = [h for h in hdrs if meta.core_id and meta.core_id in h.name]
        chosen_hdr = core_hdrs[0] if core_hdrs else (hdrs[0] if hdrs else None)
        if chosen_hdr:
            sec, feat_blocks = _parse_features_header(chosen_hdr)
            if sec > 0:
                sector_size = sec
            for fb in feat_blocks:
                covered = any(b.addr <= fb.addr and fb.end <= b.end for b in blocks)
                if not covered:
                    blocks.append(fb)
            if str(chosen_hdr) not in source_parts:
                source_parts.append(str(chosen_hdr))

    return HardwareConstraints(
        device_name=device_name,
        blocks=blocks,
        flash_sector_size=sector_size,
        source=", ".join(source_parts),
    )


def _expand_cmake_ld_path(raw: str, meta: ProjectMeta) -> Path:
    expanded = raw.strip().strip("\\").strip('"').strip("'").rstrip("\\")
    for var in ("${ProjDirPath}", "${CMAKE_CURRENT_LIST_DIR}", "${CMAKE_CURRENT_SOURCE_DIR}"):
        expanded = expanded.replace(var, str(meta.root))
    if meta.sdk_mcuxsdk_dir:
        expanded = expanded.replace("${SdkRootDirPath}", meta.sdk_mcuxsdk_dir)
    p = Path(expanded)
    if not p.is_absolute():
        p = meta.root / p
    try:
        return p.resolve()
    except OSError:
        return p


def _expand_cmake_root_ld_path(raw: str, project_root: Path) -> Path:
    expanded = raw.strip().strip("\\").strip('"').strip("'").rstrip("\\")
    for var in ("${ProjDirPath}", "${CMAKE_CURRENT_LIST_DIR}", "${CMAKE_CURRENT_SOURCE_DIR}"):
        expanded = expanded.replace(var, str(project_root))
    p = Path(expanded)
    if not p.is_absolute():
        p = project_root / p
    try:
        return p.resolve()
    except OSError:
        return p


def find_preprocessed_linker_map(project_root: Path) -> Dict[Path, Path]:
    """Map generated .ld outputs in CMakeLists.txt / build.ninja to in-project source .ld templates."""
    resolved_root = project_root.resolve()
    mapping: Dict[Path, Path] = {}

    def _record(src_tok: str, out_tok: str) -> None:
        out_path = _expand_cmake_root_ld_path(out_tok, resolved_root)
        src_path = _expand_cmake_root_ld_path(src_tok, resolved_root)
        if src_path.is_file() and src_path.is_relative_to(resolved_root) and src_path != out_path:
            mapping[out_path] = src_path

    cmake_file = resolved_root / "CMakeLists.txt"
    if cmake_file.is_file():
        try:
            txt = cmake_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            txt = ""
        for block_m in re.finditer(r"add_custom_command\s*\(([^()]*)\)", txt, re.IGNORECASE):
            block = block_m.group(1)
            out_m = re.search(r'(?:^|\s)-o\s+(?:\\?["\'])?([^\s"\'\\)]+\.ld)', block)
            if not out_m:
                continue
            cmd_m = re.search(r"\bCOMMAND\b(.*)$", block[: out_m.start()], re.DOTALL | re.IGNORECASE)
            if not cmd_m:
                continue
            for src_tok in re.findall(r'(?:\\?["\'])?([^\s"\'\\)]+\.ld)', cmd_m.group(1)):
                _record(src_tok, out_m.group(1))

    ninja_files: List[Path] = [resolved_root / "build.ninja"]
    for bdir in sorted(resolved_root.glob("build_*")):
        if bdir.is_dir():
            ninja_files.append(bdir / "build.ninja")
    for nf in ninja_files:
        if not nf.is_file():
            continue
        try:
            ntxt = nf.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for line in ntxt.splitlines():
            if not line.lstrip().startswith("COMMAND ="):
                continue
            out_m = re.search(r'(?:^|\s)-o\s+(?:\\?["\'])?([^\s"\'\\)]+\.ld)', line)
            if not out_m:
                continue
            for src_tok in re.findall(r'(?:\\?["\'])?([^\s"\'\\)]+\.ld)', line[: out_m.start()]):
                _record(src_tok, out_m.group(1))

    return mapping


def discover_linker_files(
    meta: ProjectMeta,
    explicit_ld: Optional[str] = None,
) -> Tuple[List[Path], Optional[Path]]:
    """
    Discover candidate .ld files and identify the active linker script from flags/ninja.
    Returns (candidates, active_ld_or_none).
    """
    candidates: List[Path] = []
    seen: Set[Path] = set()
    active: Optional[Path] = None
    gen_to_src = find_preprocessed_linker_map(meta.root)

    def _add(p: Path, mark_active: bool = False) -> None:
        nonlocal active
        try:
            rp = p.resolve()
        except OSError:
            rp = p
        if rp.is_file() and rp not in seen:
            seen.add(rp)
            candidates.append(rp)
        if mark_active and active is None and rp.is_file():
            active = rp

    if explicit_ld:
        cand = Path(explicit_ld).expanduser()
        if not cand.is_file():
            cand = meta.root / explicit_ld
        if not cand.is_file():
            raise FileNotFoundError(f"指定的链接脚本不存在: {explicit_ld}")
        _add(cand, mark_active=True)

    # Priority 1: Parse active -T <ld> from flags.cmake / CMakeLists.txt / build.ninja
    cfg = meta.default_build_config or "debug"
    search_files: List[Path] = [
        meta.root / "flags.cmake",
        meta.root / "CMakeLists.txt",
        meta.root / "build.ninja",
        meta.root / f"build_{cfg}" / "build.ninja",
        meta.root / "build_debug" / "build.ninja",
    ]
    for sf in search_files:
        if not sf.is_file():
            continue
        try:
            txt = sf.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for m in re.finditer(r'(?:^|\s)-T\s*(?:\\?["\'])?([^\s"\'\\)]+\.ld)', txt):
            p = _expand_cmake_ld_path(m.group(1), meta)
            try:
                rp = p.resolve()
            except OSError:
                rp = p
            if not explicit_ld and rp in gen_to_src:
                _add(gen_to_src[rp], mark_active=True)
                _add(rp)
            else:
                _add(p, mark_active=True)

    # Priority 2: Project-local linker_files/*.ld (especially pre-build freestanding) & build dir linker.ld
    if meta.export_type == "freestanding" and (meta.root / "linker_files").is_dir():
        for lf in sorted((meta.root / "linker_files").glob("*.ld")):
            _add(lf, mark_active=not explicit_ld)
    for cfg_name in dict.fromkeys([cfg, "debug", "release"]):
        gen_ld = meta.root / f"build_{cfg_name}" / "linker.ld"
        _add(gen_ld)

    # Priority 3: Scan project directory for source .ld files
    for p in sorted(meta.root.rglob("*.ld")):
        rel_parts = p.relative_to(meta.root).parts
        if "CMakeFiles" in rel_parts or p.name.endswith(".ld.bak"):
            continue
        _add(p)

    if active is None and len(candidates) == 1:
        active = candidates[0]
    return candidates, active


def _eval_numeric_expr(expr: str) -> Optional[int]:
    """Safely evaluate integer literals or simple K/M constants without eval()."""
    try:
        return parse_size_or_addr(expr)
    except ValueError:
        pass
    m = re.fullmatch(r"(.+?)\s*([+-])\s*(.+?)", expr.strip())
    if m:
        lhs = _eval_numeric_expr(m.group(1))
        rhs = _eval_numeric_expr(m.group(3))
        if lhs is not None and rhs is not None:
            return lhs + rhs if m.group(2) == "+" else lhs - rhs
    return None


def _extract_defsyms(project_root: Path, build_config: Optional[str] = None) -> Dict[str, int]:
    """Extract numeric --defsym NAME=VAL linker flags from CMake / Ninja files."""
    defsyms: Dict[str, int] = {}
    search_files: List[Path] = [
        project_root / "flags.cmake",
        project_root / "CMakeLists.txt",
        project_root / "build.ninja",
    ]
    preferred_cfg = build_config or "debug"
    cfg_ninja = project_root / f"build_{preferred_cfg}" / "build.ninja"
    if cfg_ninja.is_file():
        search_files.append(cfg_ninja)
    elif (project_root / "build_debug" / "build.ninja").is_file():
        search_files.append(project_root / "build_debug" / "build.ninja")
    else:
        for bdir in sorted(project_root.glob("build_*")):
            if bdir.is_dir() and (bdir / "build.ninja").is_file():
                search_files.append(bdir / "build.ninja")
                break

    pat = re.compile(r'(?:--defsym(?:\s*=|\s+|,)\s*)([A-Za-z_][A-Za-z0-9_]*)=([^\s"\'\\;),]+)')
    for sf in search_files:
        if not sf.is_file():
            continue
        try:
            txt = sf.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for m in pat.finditer(txt):
            sym, raw_val = m.group(1), m.group(2)
            try:
                defsyms[sym] = parse_size_or_addr(raw_val)
            except ValueError:
                pass
    return defsyms


_TOKEN_SPEC = re.compile(
    r"""
    \s*(?:
        (?P<OP2>\|\||&&|==|!=|<=|>=|<<|>>) |
        (?P<NUM>0[xX][0-9a-fA-F]+(?:\s*(?:K|KB|M|MB))?|\d+(?:\s*(?:K|KB|M|MB))?) |
        (?P<IDENT>[A-Za-z_][A-Za-z0-9_]*) |
        (?P<OP1>[?:|&^<>+\-*/%!~()])
    )
    """,
    re.VERBOSE | re.IGNORECASE,
)


class _LdExprEvaluator:
    """Safe recursive-descent evaluator for GNU ld arithmetic and DEFINED() expressions."""

    def __init__(self, symbols: Dict[str, int], defined_syms: Set[str]) -> None:
        self.symbols = symbols
        self.defined_syms = defined_syms
        self._tokens: List[Tuple[str, str]] = []
        self._pos = 0

    def evaluate(self, expr: str) -> Optional[int]:
        s = expr.strip()
        if not s:
            return None
        tokens: List[Tuple[str, str]] = []
        idx = 0
        n = len(s)
        while idx < n:
            if s[idx].isspace():
                idx += 1
                continue
            m = _TOKEN_SPEC.match(s, idx)
            if not m:
                return None
            if m.group("OP2"):
                tokens.append((m.group("OP2"), m.group("OP2")))
            elif m.group("NUM"):
                tokens.append(("NUM", m.group("NUM")))
            elif m.group("IDENT"):
                tokens.append(("IDENT", m.group("IDENT")))
            elif m.group("OP1"):
                tokens.append((m.group("OP1"), m.group("OP1")))
            idx = m.end()
        if not tokens:
            return None
        self._tokens = tokens
        self._pos = 0
        val = self._parse_ternary(True)
        if self._pos != len(self._tokens):
            return None
        return val

    def _peek(self) -> Optional[Tuple[str, str]]:
        return self._tokens[self._pos] if self._pos < len(self._tokens) else None

    def _consume(self, expected: Optional[str] = None) -> Optional[Tuple[str, str]]:
        tok = self._peek()
        if tok is None or (expected is not None and tok[0] != expected):
            return None
        self._pos += 1
        return tok

    def _parse_ternary(self, active: bool) -> Optional[int]:
        cond = self._parse_or(active)
        if self._peek() and self._peek()[0] == "?":
            self._consume("?")
            t_active = active and bool(cond)
            f_active = active and (cond is not None and not cond)
            t_val = self._parse_ternary(t_active)
            if not self._consume(":"):
                self._pos = len(self._tokens) + 1
                return None
            f_val = self._parse_ternary(f_active)
            if not active or cond is None:
                return None
            return t_val if cond else f_val
        return cond

    def _parse_or(self, active: bool) -> Optional[int]:
        left = self._parse_and(active)
        while self._peek() and self._peek()[0] == "||":
            self._consume("||")
            rhs_active = active and (left == 0)
            right = self._parse_and(rhs_active)
            if not active:
                left = None
            elif left:
                left = 1
            elif left is not None and right is not None:
                left = 1 if right else 0
            else:
                left = None
        return left

    def _parse_and(self, active: bool) -> Optional[int]:
        left = self._parse_bitor(active)
        while self._peek() and self._peek()[0] == "&&":
            self._consume("&&")
            rhs_active = active and bool(left)
            right = self._parse_bitor(rhs_active)
            if not active:
                left = None
            elif left == 0:
                left = 0
            elif left is not None and right is not None:
                left = 1 if right else 0
            else:
                left = None
        return left

    def _parse_bitor(self, active: bool) -> Optional[int]:
        left = self._parse_bitxor(active)
        while self._peek() and self._peek()[0] == "|":
            self._consume("|")
            right = self._parse_bitxor(active)
            left = (left | right) if (active and left is not None and right is not None) else None
        return left

    def _parse_bitxor(self, active: bool) -> Optional[int]:
        left = self._parse_bitand(active)
        while self._peek() and self._peek()[0] == "^":
            self._consume("^")
            right = self._parse_bitand(active)
            left = (left ^ right) if (active and left is not None and right is not None) else None
        return left

    def _parse_bitand(self, active: bool) -> Optional[int]:
        left = self._parse_eq(active)
        while self._peek() and self._peek()[0] == "&":
            self._consume("&")
            right = self._parse_eq(active)
            left = (left & right) if (active and left is not None and right is not None) else None
        return left

    def _parse_eq(self, active: bool) -> Optional[int]:
        left = self._parse_rel(active)
        while self._peek() and self._peek()[0] in ("==", "!="):
            op = self._consume()[0]
            right = self._parse_rel(active)
            if not active or left is None or right is None:
                left = None
            else:
                left = int(left == right) if op == "==" else int(left != right)
        return left

    def _parse_rel(self, active: bool) -> Optional[int]:
        left = self._parse_shift(active)
        while self._peek() and self._peek()[0] in ("<", "<=", ">", ">="):
            op = self._consume()[0]
            right = self._parse_shift(active)
            if not active or left is None or right is None:
                left = None
            elif op == "<":
                left = int(left < right)
            elif op == "<=":
                left = int(left <= right)
            elif op == ">":
                left = int(left > right)
            else:
                left = int(left >= right)
        return left

    def _parse_shift(self, active: bool) -> Optional[int]:
        left = self._parse_add(active)
        while self._peek() and self._peek()[0] in ("<<", ">>"):
            op = self._consume()[0]
            right = self._parse_add(active)
            if not active or left is None or right is None or right < 0:
                left = None
            else:
                left = (left << right) if op == "<<" else (left >> right)
        return left

    def _parse_add(self, active: bool) -> Optional[int]:
        left = self._parse_mul(active)
        while self._peek() and self._peek()[0] in ("+", "-"):
            op = self._consume()[0]
            right = self._parse_mul(active)
            if not active or left is None or right is None:
                left = None
            else:
                left = (left + right) if op == "+" else (left - right)
        return left

    def _parse_mul(self, active: bool) -> Optional[int]:
        left = self._parse_unary(active)
        while self._peek() and self._peek()[0] in ("*", "/", "%"):
            op = self._consume()[0]
            right = self._parse_unary(active)
            if not active or left is None or right is None:
                left = None
            elif op == "*":
                left = left * right
            elif right == 0:
                left = None
            elif op == "/":
                left = left // right
            else:
                left = left % right
        return left

    def _parse_unary(self, active: bool) -> Optional[int]:
        tok = self._peek()
        if tok and tok[0] in ("+", "-", "!", "~"):
            op = self._consume()[0]
            val = self._parse_unary(active)
            if not active or val is None:
                return None
            if op == "+":
                return val
            if op == "-":
                return -val
            if op == "!":
                return int(not val)
            return ~val
        return self._parse_primary(active)

    def _parse_primary(self, active: bool) -> Optional[int]:
        tok = self._peek()
        if tok is None:
            self._pos = len(self._tokens) + 1
            return None
        kind, val = tok
        if kind == "(":
            self._consume("(")
            inner = self._parse_ternary(active)
            if not self._consume(")"):
                self._pos = len(self._tokens) + 1
                return None
            return inner
        if kind == "NUM":
            self._consume("NUM")
            if not active:
                return None
            try:
                return parse_size_or_addr(val)
            except ValueError:
                return None
        if kind == "IDENT":
            self._consume("IDENT")
            if val.upper() == "DEFINED" and self._peek() and self._peek()[0] == "(":
                self._consume("(")
                sym_tok = self._consume("IDENT")
                if not sym_tok or not self._consume(")"):
                    self._pos = len(self._tokens) + 1
                    return None
                return int(sym_tok[1] in self.defined_syms) if active else None
            if not active:
                return None
            return self.symbols.get(val)
        self._pos = len(self._tokens) + 1
        return None


def parse_linker_file(
    ld_path: Path,
    project_root: Path,
    defsyms: Optional[Dict[str, int]] = None,
    build_config: Optional[str] = None,
) -> LinkerDocument:
    """Parse a GNU ld script into structured regions, symbols, and SECTIONS references."""
    resolved_ld = ld_path.resolve()
    resolved_root = project_root.resolve()
    is_readonly = False
    readonly_reason = ""

    if not resolved_ld.is_relative_to(resolved_root):
        is_readonly = True
        readonly_reason = "位于公共 SDK / 工程目录之外，已启用只读保护"
    else:
        gen_to_src = find_preprocessed_linker_map(resolved_root)
        if resolved_ld in gen_to_src:
            src_ld = gen_to_src[resolved_ld]
            src_rel = (
                str(src_ld.relative_to(resolved_root))
                if src_ld.is_relative_to(resolved_root)
                else str(src_ld)
            )
            is_readonly = True
            readonly_reason = f"编译期由 {src_rel} 预处理生成，请直接编辑源模板"

    raw_bytes = resolved_ld.read_bytes()
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    newline = "\r\n" if b"\r\n" in raw_bytes else "\n"
    raw_text = raw_bytes.decode("utf-8-sig" if has_bom else "utf-8", errors="ignore").replace("\r\n", "\n")
    masked = _mask_c_comments(raw_text)
    has_preprocessor = bool(re.search(r"(?m)^\s*#\s*(?:if|ifdef|ifndef|define)\b", masked))

    eff_defsyms = dict(defsyms) if defsyms is not None else _extract_defsyms(resolved_root, build_config=build_config)
    eval_env: Dict[str, int] = dict(eff_defsyms)
    defined_syms: Set[str] = set(eff_defsyms.keys())
    evaluator = _LdExprEvaluator(eval_env, defined_syms)

    mem_span = _find_block_span(masked, r"\bMEMORY\s*\{")
    pre_mem_text = masked[: mem_span[0]] if mem_span is not None else masked
    assign_re = re.compile(
        r"(?m)^\s*(?:"
        r"#\s*define\s+([A-Za-z_][A-Za-z0-9_]*)[ \t]+([^\s\\][^\\\n]*?)\s*$|"
        r"PROVIDE\s*\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^;)]+?)\s*\)\s*;?|"
        r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^;]+?)\s*;"
        r")"
    )
    for am in assign_re.finditer(pre_mem_text):
        sym_name = (am.group(1) or am.group(3) or am.group(5) or "").strip()
        expr = (am.group(2) or am.group(4) or am.group(6) or "").strip()
        if not sym_name or not expr:
            continue
        val = evaluator.evaluate(expr)
        if val is not None:
            eval_env[sym_name] = val
            defined_syms.add(sym_name)

    regions: List[MemoryRegion] = []
    memory_raw_lines: List[str] = []
    memory_region_line_indices: Set[int] = set()
    if mem_span is not None:
        mem_body = masked[mem_span[0] : mem_span[1]]
        raw_mem_body = raw_text[mem_span[0] : mem_span[1]]
        memory_raw_lines = raw_mem_body.split("\n")
        reg_re = re.compile(
            r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*(?:\(([^)]*)\))?\s*:\s*"
            r"(?:ORIGIN|ORG|o)\s*=\s*([^,]+?)\s*,\s*"
            r"(?:LENGTH|LEN|l)\s*=\s*(.+?)\s*$",
            re.IGNORECASE,
        )
        for line_idx, (line, raw_line) in enumerate(zip(mem_body.split("\n"), memory_raw_lines)):
            m = reg_re.match(line)
            if not m:
                continue
            rname = m.group(1).strip()
            rattr = (m.group(2) or "RX").strip().upper()
            orig_expr = m.group(3).strip()
            len_expr = m.group(4).strip()
            orig_val = evaluator.evaluate(orig_expr)
            len_val = evaluator.evaluate(len_expr)
            memory_region_line_indices.add(line_idx)
            regions.append(
                MemoryRegion(
                    name=rname,
                    attr=rattr,
                    origin=orig_val if orig_val is not None else 0,
                    length=len_val if len_val is not None else SYMBOLIC_LEN,
                    origin_expr=orig_expr,
                    length_expr=len_expr,
                    editable=True,
                    modified=False,
                    raw_line=raw_line,
                    mem_line_idx=line_idx,
                )
            )

    symbols: Dict[str, LinkerSymbol] = {}
    for sym_name in ("HEAP_SIZE", "STACK_SIZE"):
        sm = re.search(
            rf"(?m)^(\s*(?:PROVIDE\s*\(\s*)?{sym_name}\s*=\s*.*?(0[xX][0-9a-fA-F]+|\d+)\s*\)?\s*;?)\s*$",
            masked,
        )
        if sm:
            start, end = sm.span(1)
            raw_line = raw_text[start:end]
            val = eval_env.get(sym_name)
            if val is None:
                val = parse_size_or_addr(sm.group(2))
            symbols[sym_name] = LinkerSymbol(name=sym_name, value=val, raw_line=raw_line)

    referenced: Set[str] = set()
    sec_span = _find_block_span(masked, r"\bSECTIONS\s*\{")
    if sec_span is not None:
        sec_body = masked[sec_span[0] : sec_span[1]]
        for rm in re.finditer(r"(?:AT\s*)?>\s*([A-Za-z_][A-Za-z0-9_]*)", sec_body):
            referenced.add(rm.group(1))

    return LinkerDocument(
        path=resolved_ld,
        raw_text=raw_text,
        is_readonly=is_readonly,
        readonly_reason=readonly_reason,
        has_preprocessor=has_preprocessor,
        regions=regions,
        symbols=symbols,
        referenced_regions=referenced,
        memory_span=mem_span,
        eval_symbols=eval_env,
        newline=newline,
        has_bom=has_bom,
        memory_raw_lines=memory_raw_lines,
        memory_region_line_indices=memory_region_line_indices,
        build_config=build_config,
    )


def mark_initial_chip_bounds(doc: LinkerDocument, hw: HardwareConstraints) -> None:
    """Record which regions already lay outside chip.yml blocks before editing."""
    if not hw.blocks:
        return
    for r in doc.regions:
        if r.length <= 0:
            r.initial_out_of_chip = False
            continue
        exact = next((b for b in hw.blocks if b.addr <= r.origin and r.end <= b.end), None)
        r.initial_out_of_chip = exact is None


def find_enclosing_block(region: MemoryRegion, blocks: List[MemoryBlock]) -> Optional[MemoryBlock]:
    """Find the physical MemoryBlock enclosing region.origin (or full range)."""
    if region.length > 0:
        for b in blocks:
            if b.addr <= region.origin and region.end <= b.end:
                return b
    for b in blocks:
        if b.addr <= region.origin < b.end:
            return b
    return None


def can_delete_region(doc: LinkerDocument, region_name: str) -> Tuple[bool, str]:
    """Check whether deleting region_name is safe (not referenced in SECTIONS)."""
    if region_name in doc.referenced_regions:
        return (
            False,
            f"分区 '{region_name}' 仍在 SECTIONS 中被引用（> {region_name}），直接删除会导致链接失败！",
        )
    return True, ""


VALID_LD_ATTR_CHARS = frozenset("RWXAIL!")


def validate_region_attr(raw: str) -> Tuple[bool, str]:
    """Validate GNU ld MEMORY region attributes (allowed flags: R, W, X, A, I, L, !)."""
    norm = raw.strip().upper()
    if not norm or not any(ch.isalpha() for ch in norm) or not set(norm).issubset(VALID_LD_ATTR_CHARS):
        return (
            False,
            f"非法分区属性 {raw!r}（GNU ld 仅支持 R/W/X/A/I/L/!，常见: RX / RW / R / RWX）",
        )
    return True, norm


def _is_symbolic_region(r: MemoryRegion) -> bool:
    if r.modified:
        return False
    if not r.origin_expr and not r.length_expr:
        return False
    return _eval_numeric_expr(r.origin_expr) is None or _eval_numeric_expr(r.length_expr) is None


def validate_layout(doc: LinkerDocument, hw: HardwareConstraints) -> List[ValidationIssue]:
    """Validate region bounds, overlaps, permissions, and alignment constraints."""
    issues: List[ValidationIssue] = []
    seen_names: Dict[str, int] = {}

    for r in doc.regions:
        ok_attr, attr_res = validate_region_attr(r.attr or "")
        if not ok_attr:
            issues.append(
                ValidationIssue("error", "INVALID_ATTR", f"分区 {r.name}: {attr_res}", [r.name])
            )
        seen_names[r.name] = seen_names.get(r.name, 0) + 1
    dups = [n for n, cnt in seen_names.items() if cnt > 1]
    for d in dups:
        issues.append(
            ValidationIssue("error", "DUPLICATE_NAME", f"分区名称重复: {d}", [d])
        )

    numeric_regions = [r for r in doc.regions if r.length > 0]
    for r in doc.regions:
        if r.length == SYMBOLIC_LEN or r.length == 0:
            continue
        is_sym = _is_symbolic_region(r)
        if r.origin < 0 or r.length < 0:
            issues.append(
                ValidationIssue(
                    "error",
                    "INVALID_RANGE",
                    f"分区 {r.name} 起止或大小无效: ORIGIN=0x{r.origin:08X}, LENGTH=0x{r.length:X}",
                    [r.name],
                )
            )
            continue

        if (r.origin % 4) != 0 or (r.length % 4) != 0:
            sev = "warning" if is_sym else "error"
            issues.append(
                ValidationIssue(
                    sev,
                    "ALIGN_4B",
                    f"分区 {r.name} 未按 4 字节对齐 (ORIGIN=0x{r.origin:08X}, LENGTH=0x{r.length:X})",
                    [r.name],
                )
            )

        if hw.blocks:
            exact = next((b for b in hw.blocks if b.addr <= r.origin and r.end <= b.end), None)
            if exact is None:
                start_hit = next((b for b in hw.blocks if b.addr <= r.origin < b.end), None)
                sev = "warning" if (is_sym or r.initial_out_of_chip) else "error"
                if start_hit is not None:
                    over = r.end - start_hit.end
                    issues.append(
                        ValidationIssue(
                            sev,
                            "OUT_OF_BOUNDS",
                            f"分区 {r.name} 结尾 0x{r.end:08X} 超出物理块 {start_hit.name} "
                            f"(上限 0x{start_hit.end:08X})，溢出 {format_size_human(over)} ({over} B)",
                            [r.name],
                        )
                    )
                else:
                    code = "UNKNOWN_BLOCK" if sev == "warning" else "OUT_OF_BOUNDS"
                    issues.append(
                        ValidationIssue(
                            sev,
                            code,
                            f"分区 {r.name} [0x{r.origin:08X}, 0x{r.end:08X}) 不在 chip.yml 声明的物理内存范围内",
                            [r.name],
                        )
                    )
            else:
                if exact.access == "RO" and "W" in r.attr.upper():
                    issues.append(
                        ValidationIssue(
                            "error",
                            "ACCESS_MISMATCH",
                            f"可写分区 {r.name} ({r.attr}) 落入了只读物理块 {exact.name} ({exact.mem_type})",
                            [r.name],
                        )
                    )
                if (
                    hw.flash_sector_size > 0
                    and exact.mem_type.lower() == "flash"
                    and r.name not in ("m_interrupts", "m_text")
                ):
                    if (r.origin % hw.flash_sector_size) != 0 or (r.length % hw.flash_sector_size) != 0:
                        issues.append(
                            ValidationIssue(
                                "warning",
                                "SECTOR_ALIGN",
                                f"Flash 分区 {r.name} 未按扇区大小 ({format_size_human(hw.flash_sector_size)}) 对齐",
                                [r.name],
                            )
                        )

    # Pairwise overlap check
    sorted_regs = sorted(numeric_regions, key=lambda x: (x.origin, x.end))
    for i in range(len(sorted_regs)):
        a = sorted_regs[i]
        if a.length <= 0:
            continue
        for j in range(i + 1, len(sorted_regs)):
            b = sorted_regs[j]
            if b.origin >= a.end:
                break
            ov_start = max(a.origin, b.origin)
            ov_end = min(a.end, b.end)
            if ov_start < ov_end:
                ov_bytes = ov_end - ov_start
                issues.append(
                    ValidationIssue(
                        "error",
                        "OVERLAP",
                        f"地址踩踏: {a.name} 与 {b.name} 在 [0x{ov_start:08X}, 0x{ov_end:08X}) 重叠 {ov_bytes} B",
                        [a.name, b.name],
                    )
                )

    return issues


def format_region_ld_line(r: MemoryRegion) -> str:
    """Format a single MEMORY region line identically to save_linker_file output."""
    if not r.modified and r.raw_line:
        return r.raw_line
    attr_str = r.attr or "RX"
    attr_col = f"({attr_str})"
    write_numeric = (
        r.length >= 0
        and (
            r.modified
            or (not r.origin_expr and not r.length_expr)
            or (_eval_numeric_expr(r.origin_expr) is not None and _eval_numeric_expr(r.length_expr) is not None)
        )
    )
    if write_numeric:
        return f"  {r.name:<21} {attr_col:<5} : ORIGIN = 0x{r.origin:08X}, LENGTH = 0x{r.length:08X}"
    return f"  {r.name:<21} {attr_col:<5} : ORIGIN = {r.origin_expr}, LENGTH = {r.length_expr}"


def _build_memory_body(doc: LinkerDocument) -> str:
    """Splice modified/added/deleted regions back into MEMORY raw lines preserving comments and #if directives."""
    if not doc.memory_raw_lines:
        return "\n" + "\n".join(format_region_ld_line(r) for r in doc.regions) + "\n"

    region_by_idx = {r.mem_line_idx: r for r in doc.regions if r.mem_line_idx is not None}
    added_lines = [format_region_ld_line(r) for r in doc.regions if r.mem_line_idx is None]

    new_lines: List[str] = []
    last_region_out_pos: Optional[int] = None
    for idx, orig_line in enumerate(doc.memory_raw_lines):
        if idx in doc.memory_region_line_indices:
            reg = region_by_idx.get(idx)
            if reg is not None:
                new_lines.append(format_region_ld_line(reg))
                last_region_out_pos = len(new_lines)
        else:
            new_lines.append(orig_line)

    if added_lines:
        if last_region_out_pos is not None:
            new_lines[last_region_out_pos:last_region_out_pos] = added_lines
        elif len(new_lines) >= 2 and new_lines[-1] == "":
            new_lines[-1:-1] = added_lines
        elif new_lines == [""]:
            new_lines = ["", *added_lines, ""]
        else:
            new_lines.extend(added_lines)

    return "\n".join(new_lines)


def save_linker_file(
    doc: LinkerDocument,
    project_root: Path,
    hw: HardwareConstraints,
) -> Path:
    """Validate and atomically write modified MEMORY regions back to doc.path."""
    resolved_ld = doc.path.resolve()
    resolved_root = project_root.resolve()
    if doc.is_readonly or not resolved_ld.is_relative_to(resolved_root):
        raise PermissionError(
            f"禁止修改只读或公共 SDK 链接脚本: {resolved_ld}"
        )
    if doc.memory_span is None:
        raise ValueError("当前链接脚本未找到可识别的 MEMORY { ... } 区块，无法写回。")

    issues = validate_layout(doc, hw)
    errors = [iss for iss in issues if iss.severity == "error"]
    if errors:
        raise ValueError("布局校验未通过，禁止保存:\n" + "\n".join(f"- {e.message}" for e in errors))

    new_mem_body = _build_memory_body(doc)
    start, end = doc.memory_span
    new_text = doc.raw_text[:start] + new_mem_body + doc.raw_text[end:]

    file_encoding = "utf-8-sig" if doc.has_bom else "utf-8"
    file_newline = doc.newline or "\n"
    orig_mode = stat.S_IMODE(resolved_ld.stat().st_mode)

    fd, tmp_name = tempfile.mkstemp(prefix=".mcx-ld-", dir=str(resolved_ld.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=file_encoding, newline=file_newline) as f:
            f.write(new_text)
        os.chmod(tmp_path, orig_mode)
        os.replace(tmp_path, resolved_ld)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    for gen_ld, src_ld in find_preprocessed_linker_map(resolved_root).items():
        if src_ld == resolved_ld and gen_ld.is_relative_to(resolved_root) and gen_ld.is_file():
            gen_ld.unlink(missing_ok=True)

    root_linker = resolved_root / "linker.ld"
    rel_parent_parts = {p.lower() for p in resolved_ld.relative_to(resolved_root).parts[:-1]}
    if "gcc" in rel_parent_parts and resolved_ld != root_linker and root_linker.is_file():
        root_linker.unlink(missing_ok=True)

    # Clear stale .elf binaries so `mcx-cli build` re-links directly without full clean
    for elf_path in list(resolved_root.glob("*.elf")) + list(resolved_root.glob("build_*/*.elf")):
        if elf_path.is_file():
            elf_path.unlink(missing_ok=True)

    updated_doc = parse_linker_file(resolved_ld, project_root, build_config=doc.build_config)
    mark_initial_chip_bounds(updated_doc, hw)
    doc.raw_text = updated_doc.raw_text
    doc.memory_span = updated_doc.memory_span
    doc.memory_raw_lines = updated_doc.memory_raw_lines
    doc.memory_region_line_indices = updated_doc.memory_region_line_indices
    doc.regions = updated_doc.regions
    doc.symbols = updated_doc.symbols
    doc.referenced_regions = updated_doc.referenced_regions
    doc.newline = updated_doc.newline
    doc.has_bom = updated_doc.has_bom
    return resolved_ld
