"""Shared Curses display-width, CJK line-wrapping, and PDCurses-safe rendering helpers."""

import curses
import unicodedata
from typing import List, Optional

from mcx_cli.utils import IS_WINDOWS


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


def pad_to_width(text: str, target_width: int) -> str:
    """Truncate or right-pad text using CJK display width instead of str len."""
    if target_width <= 0:
        return ""
    clipped = truncate_to_width(text, target_width)
    pad = max(0, target_width - str_display_width(clipped))
    return clipped + (" " * pad)


def fit_width(text: str, max_width: int, pad: bool = False) -> str:
    """Single-line sanitize + CJK display-width clip (with optional right padding)."""
    clean = text.replace("\n", " ").replace("\r", "")
    return pad_to_width(clean, max_width) if pad else truncate_to_width(clean, max_width)


def wrap_single_line(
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


def wrap_text_to_width(text: str, max_width: int, max_lines: int) -> List[str]:
    """Wrap text to fit within max_width columns across at most max_lines lines."""
    cleaned = " ".join(text.split())
    return wrap_single_line(cleaned, max_width, max_lines=max_lines, ellipsis_on_truncate=True)


def wrap_paragraph_lines(text: str, max_width: int) -> List[str]:
    """Wrap multi-line text to max_width columns without truncation, preserving blank lines."""
    if not text or max_width <= 0:
        return []
    out: List[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.rstrip()
        if not stripped:
            out.append("")
        else:
            out.extend(wrap_single_line(stripped, max_width))
    return out


def clear_screen(stdscr) -> None:
    """Clear curses screen; force full redraw on Windows PDCurses to prevent wide-char ghosts."""
    if IS_WINDOWS:
        stdscr.clear()
    else:
        stdscr.erase()


def prepare_addstr_text(text: str, avail: int, is_windows: Optional[bool] = None) -> str:
    """Clip text to avail display columns and compensate for PDCurses wide-char length bias on Windows."""
    win = IS_WINDOWS if is_windows is None else is_windows
    clipped = truncate_to_width(text.replace("\n", " ").replace("\r", ""), avail)
    if win:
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
    out = prepare_addstr_text(text, avail)
    try:
        stdscr.addstr(y, x, out, attr)
    except curses.error:
        pass
