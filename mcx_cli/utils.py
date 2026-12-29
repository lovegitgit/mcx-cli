"""Shared platform and WSL2/Windows path conversion helpers for mcx-cli."""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"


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


def wsl_to_win_path(path: Path, slash: str = "/") -> str:
    """Convert a POSIX or WSL2 /mnt/<drive> path into a Windows-formatted path string."""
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
