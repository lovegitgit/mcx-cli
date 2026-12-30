"""Shared platform and WSL2/Windows path conversion helpers for mcx-cli."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"


def atomic_write_text(
    target: Path,
    text: str,
    newline: str = "\n",
    executable: bool = False,
) -> None:
    """Atomically write UTF-8 text via a same-directory temp file and os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}-", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as f:
            f.write(text)
        if executable and not IS_WINDOWS:
            os.chmod(tmp_path, 0o755)
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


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
    m_drive_only = re.match(r"^([A-Za-z]):$", s)
    if m_drive_only:
        return Path(f"/mnt/{m_drive_only.group(1).lower()}")
    return Path(s).expanduser()


def path_to_wsl_posix(path: Path) -> str:
    """Convert a Windows drive path (D:\\foo) or POSIX path into a WSL/Linux POSIX path string."""
    raw_s = str(path)
    m_win = re.match(r"^([a-zA-Z]):(?:[\\/](.*))?$", raw_s)
    if m_win:
        drive = m_win.group(1).lower()
        rest = (m_win.group(2) or "").replace("\\", "/").strip("/")
        return f"/mnt/{drive}/{rest}" if rest else f"/mnt/{drive}"
    return path.as_posix()


def wsl_to_win_path(path: Path, slash: str = "/") -> str:
    """Convert a POSIX or WSL2 /mnt/<drive> path into a Windows-formatted path string."""
    raw_s = str(path)

    # Already a Windows drive path (e.g. D:\foo or d:/foo)
    m_win = re.match(r"^([a-zA-Z]):(?:[\\/](.*))?$", raw_s)
    if m_win:
        drive = m_win.group(1).upper()
        rest = (m_win.group(2) or "").replace("\\", "/").strip("/")
        rest_fmt = rest.replace("/", slash)
        return f"{drive}:{slash}{rest_fmt}" if rest_fmt else f"{drive}:{slash}"

    # Already a UNC path (e.g. \\wsl.localhost\Ubuntu\... or //wsl.localhost/Ubuntu/...)
    if raw_s.startswith("\\\\") or raw_s.startswith("//"):
        body = raw_s[2:].replace("\\", "/").strip("/")
        prefix = "\\\\" if slash == "\\" else "//"
        return f"{prefix}{body.replace('/', slash)}" if body else prefix

    # Resolve symlinks and relative paths safely before checking /mnt/<drive>
    try:
        s = str(path.expanduser().resolve(strict=False))
    except OSError:
        s = raw_s

    if IS_WINDOWS:
        m_wsl = re.match(r"^/mnt/([a-zA-Z])(?:/(.*))?$", s)
        if m_wsl:
            drive = m_wsl.group(1).upper()
            rest = (m_wsl.group(2) or "").replace("/", slash)
            return f"{drive}:{slash}{rest}" if rest else f"{drive}:{slash}"
        m_win_resolved = re.match(r"^([a-zA-Z]):(?:[\\/](.*))?$", s)
        if m_win_resolved:
            drive = m_win_resolved.group(1).upper()
            rest = (m_win_resolved.group(2) or "").replace("\\", slash).replace("/", slash)
            return f"{drive}:{slash}{rest}" if rest else f"{drive}:{slash}"
        return s.replace("\\", slash).replace("/", slash)

    m = re.match(r"^/mnt/([a-zA-Z])(?:/(.*))?$", s)
    if m:
        drive = m.group(1).upper()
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
                m_wp = re.match(r"^([a-zA-Z]):(.*)$", win_p)
                if m_wp:
                    win_p = f"{m_wp.group(1).upper()}:{m_wp.group(2)}"
                return win_p.replace("\\", slash) if slash != "\\" else win_p
        except (OSError, subprocess.SubprocessError):
            pass
    return s.replace("/", slash)
