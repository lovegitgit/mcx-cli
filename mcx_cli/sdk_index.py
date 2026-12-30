"""SDK discovery, SQLite example indexing, build config parsing, and fuzzy matching."""

import hashlib
import os
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import yaml

from mcx_cli.config import load_config
from mcx_cli.models import (
    DEFAULT_SDK_PATH,
    FALLBACK_CACHE_DIR,
    INDEX_FILENAME,
    INDEX_SCHEMA_VERSION,
    AppConfig,
    ExampleInfo,
    SdkInfo,
)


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


def _read_git_head_signature(repo_dir: Path) -> str:
    """Read lightweight Git HEAD commit/ref signature without spawning a git subprocess."""
    git_entry: Optional[Path] = None
    for cand in (repo_dir / ".git", repo_dir.parent / ".git"):
        if cand.exists():
            git_entry = cand
            break
    if git_entry is None:
        return ""

    try:
        if git_entry.is_file():
            first_line = git_entry.read_text(encoding="utf-8", errors="ignore").strip()
            if not first_line.startswith("gitdir:"):
                return ""
            raw_gitdir = first_line[len("gitdir:") :].strip()
            git_dir = (git_entry.parent / raw_gitdir).resolve()
        else:
            git_dir = git_entry

        head_file = git_dir / "HEAD"
        if not head_file.is_file():
            return ""
        head_txt = head_file.read_text(encoding="utf-8", errors="ignore").strip()
        if head_txt.startswith("ref:"):
            ref_rel = head_txt[len("ref:") :].strip()
            ref_file = git_dir / ref_rel
            if ref_file.is_file():
                return ref_file.read_text(encoding="utf-8", errors="ignore").strip()
            packed = git_dir / "packed-refs"
            if packed.is_file():
                return f"{ref_rel}@{int(packed.stat().st_mtime)}"
            return ref_rel
        return head_txt
    except OSError:
        return ""


def _sdk_cache_fingerprint(mcuxsdk_dir: Path) -> str:
    """Compute a fast composite cache invalidation fingerprint shared across Windows and WSL2."""
    parts: List[str] = []
    for rel, include_size in (("examples", False), ("examples/_boards", False), ("MCUX_VERSION", True)):
        target = mcuxsdk_dir / rel
        try:
            st = target.stat()
            if include_size:
                parts.append(f"{rel}:{int(st.st_mtime)}:{st.st_size}")
            else:
                parts.append(f"{rel}:{int(st.st_mtime)}")
        except OSError:
            parts.append(f"{rel}:0")
    git_sig = _read_git_head_signature(mcuxsdk_dir)
    if git_sig:
        parts.append(f"git:{git_sig}")
    return "|".join(parts)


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


def _query_examples_from_sqlite(
    db_path: Path,
    board: str,
    expected_fingerprint: str,
) -> Optional[List[ExampleInfo]]:
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        cur = conn.cursor()
        meta = dict(cur.execute("SELECT key, value FROM meta").fetchall())
        if meta.get("schema_version") != INDEX_SCHEMA_VERSION:
            conn.close()
            return None
        if meta.get("cache_fingerprint") != expected_fingerprint:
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
    cache_fp = _sdk_cache_fingerprint(sdk.mcuxsdk_dir)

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
            ("cache_fingerprint", cache_fp),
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
    cache_fp = _sdk_cache_fingerprint(sdk.mcuxsdk_dir)

    if not force_refresh:
        existing = _existing_db_path(sdk)
        if existing:
            cached = _query_examples_from_sqlite(existing, board, cache_fp)
            if cached is not None:
                return cached

    db_path = build_sdk_sqlite_index(sdk, progress_cb=progress_cb)
    loaded = _query_examples_from_sqlite(db_path, board, cache_fp)
    return loaded if loaded is not None else []


def _apply_armgcc_items(configs: List[str], items: object) -> bool:
    """Apply +armgcc@<cfg> and -armgcc@<cfg> entries from an example.yml list."""
    if not isinstance(items, list):
        return False
    saw_plus = False
    for raw in items:
        s = str(raw).strip()
        if s.startswith("+armgcc@"):
            cfg = s[len("+armgcc@") :].strip()
            if cfg and cfg not in configs:
                configs.append(cfg)
            saw_plus = True
        elif s.startswith("-armgcc@"):
            cfg = s[len("-armgcc@") :].strip()
            if cfg in configs:
                configs.remove(cfg)
    return saw_plus


def discover_build_configs(sdk: SdkInfo, board: str, ex: ExampleInfo) -> List[str]:
    """Read supported armgcc build configs from board and example example.yml files."""
    if not sdk.mcuxsdk_dir:
        return ["debug", "release"]
    mcux = sdk.mcuxsdk_dir
    configs: List[str] = []
    saw_board_cfg = False

    board_ymls = [mcux / "examples" / "_boards" / board / "example.yml"]
    if ex.core_id:
        board_ymls.append(mcux / "examples" / "_boards" / board / ex.core_id / "example.yml")
    for byml in board_ymls:
        if not byml.is_file():
            continue
        try:
            data = yaml.safe_load(byml.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            data = None
        if isinstance(data, dict) and _apply_armgcc_items(configs, data.get("board.toolchains")):
            saw_board_cfg = True

    if not saw_board_cfg or not configs:
        configs = ["debug", "release"]

    ex_yml = mcux / ex.rel_path / "example.yml"
    if ex_yml.is_file():
        try:
            ex_data = yaml.safe_load(ex_yml.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            ex_data = None
        if isinstance(ex_data, dict):
            for body in ex_data.values():
                if not isinstance(body, dict):
                    continue
                boards_map = body.get("boards")
                if not isinstance(boards_map, dict):
                    continue
                if ex.board_key and ex.board_key in boards_map:
                    _apply_armgcc_items(configs, boards_map.get(ex.board_key))
                elif board in boards_map:
                    _apply_armgcc_items(configs, boards_map.get(board))

    ordered: List[str] = []
    for preferred in ("debug", "release"):
        if preferred in configs and preferred not in ordered:
            ordered.append(preferred)
    for cfg in configs:
        if cfg not in ordered:
            ordered.append(cfg)
    return ordered or ["debug", "release"]


def fuzzy_score(query: str, text: str) -> Optional[int]:
    """
    Case-insensitive contiguous substring matcher:
      1. Exact match
      2. Prefix match
      3. Contiguous substring match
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
