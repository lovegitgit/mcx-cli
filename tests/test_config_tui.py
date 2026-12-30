"""Automated regression tests for mcx_cli.config_tui and `mcx-cli config` CLI."""

import curses
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from mcx_cli.config import load_config, save_config
from mcx_cli.config_tui import (
    _run_config_tui,
    add_sdk_search_path,
    apply_config_edit,
    build_config_rows,
    cmd_config,
    delete_or_clear_row,
    format_config_json_preview,
    parse_config_ex_command,
    validate_config,
)
from mcx_cli.models import AppConfig
from mcx_cli.utils import IS_WINDOWS


class _ScriptedScreen:
    """Minimal headless curses screen stub for scripted _run_config_tui tests."""

    def __init__(self, keys):
        self._keys = list(keys)

    def getmaxyx(self):
        return (32, 128)

    def erase(self):
        pass

    def clear(self):
        pass

    def addstr(self, y, x, s, attr=0):
        pass

    def move(self, y, x):
        pass

    def refresh(self):
        pass

    def get_wch(self):
        if not self._keys:
            raise AssertionError("ScriptedScreen ran out of keys before exiting")
        return self._keys.pop(0)


class ConfigTuiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_curses = (
            curses.set_escdelay,
            curses.start_color,
            curses.use_default_colors,
            curses.has_colors,
            curses.init_pair,
            curses.color_pair,
            curses.curs_set,
        )
        curses.set_escdelay = lambda _v: None
        curses.start_color = lambda: None
        curses.use_default_colors = lambda: None
        curses.has_colors = lambda: False
        curses.init_pair = lambda _i, _f, _b: None
        curses.color_pair = lambda _n: 0
        curses.curs_set = lambda _v: 0

    def tearDown(self) -> None:
        (
            curses.set_escdelay,
            curses.start_color,
            curses.use_default_colors,
            curses.has_colors,
            curses.init_pair,
            curses.color_pair,
            curses.curs_set,
        ) = self._orig_curses

    def test_build_rows_and_apply_config_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sdk1 = base / "sdk1"
            sdk2 = base / "sdk2"
            sdk1.mkdir()
            sdk2.mkdir()
            cfg = AppConfig(
                sdk_search_paths=[sdk1],
                default_sdk=sdk1,
                default_jobs=10,
                theme="dark",
                colors={"title": "cyan"},
                example_detail_lines=3,
                jlink_path=None,
            )

            rows = build_config_rows(cfg)
            by_key = {r.key: r for r in rows}
            self.assertEqual(by_key["default_jobs"].value, "10")
            self.assertEqual(by_key["theme"].value, "dark")
            self.assertEqual(by_key["sdk_search_paths[0]"].status, "OK")
            self.assertEqual(by_key["colors.title"].value, "cyan")
            self.assertEqual(by_key["colors.accent"].value, "(default)")

            # default_jobs valid & invalid
            self.assertFalse(apply_config_edit(cfg, by_key["default_jobs"], "0")[0])
            self.assertFalse(apply_config_edit(cfg, by_key["default_jobs"], "abc")[0])
            self.assertTrue(apply_config_edit(cfg, by_key["default_jobs"], "24")[0])
            self.assertEqual(cfg.default_jobs, 24)

            # theme valid & invalid
            self.assertFalse(apply_config_edit(cfg, by_key["theme"], "neon")[0])
            self.assertTrue(apply_config_edit(cfg, by_key["theme"], "auto")[0])
            self.assertEqual(cfg.theme, "auto")

            # example_detail_lines valid & invalid
            self.assertFalse(apply_config_edit(cfg, by_key["example_detail_lines"], "99")[0])
            self.assertTrue(apply_config_edit(cfg, by_key["example_detail_lines"], "6")[0])
            self.assertEqual(cfg.example_detail_lines, 6)

            # default_sdk clear & set
            self.assertTrue(apply_config_edit(cfg, by_key["default_sdk"], "clear")[0])
            self.assertIsNone(cfg.default_sdk)
            self.assertTrue(apply_config_edit(cfg, by_key["default_sdk"], str(sdk2))[0])
            self.assertEqual(cfg.default_sdk, sdk2)

            # jlink_path set & clear
            fake_jlink = base / ("JLink.exe" if IS_WINDOWS else "JLinkExe")
            fake_jlink.write_text("#!/bin/sh\n", encoding="utf-8")
            fake_jlink.chmod(0o755)
            self.assertTrue(apply_config_edit(cfg, by_key["jlink_path"], str(fake_jlink))[0])
            self.assertEqual(cfg.jlink_path, fake_jlink)
            self.assertTrue(apply_config_edit(cfg, by_key["jlink_path"], "none")[0])
            self.assertIsNone(cfg.jlink_path)

            # sdk_search_paths edit
            self.assertFalse(apply_config_edit(cfg, by_key["sdk_search_paths[0]"], "")[0])
            self.assertTrue(apply_config_edit(cfg, by_key["sdk_search_paths[0]"], str(sdk2))[0])
            self.assertEqual(cfg.sdk_search_paths, [sdk2])

            # colors.* override & reset
            self.assertFalse(apply_config_edit(cfg, by_key["colors.title"], "rainbow")[0])
            self.assertTrue(apply_config_edit(cfg, by_key["colors.title"], "green")[0])
            self.assertEqual(cfg.colors["title"], "green")
            self.assertTrue(apply_config_edit(cfg, by_key["colors.title"], "(default)")[0])
            self.assertNotIn("title", cfg.colors)

            self.assertIn('"theme"', format_config_json_preview(cfg, by_key["theme"]))

    def test_add_delete_validate_and_ex_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sdk1 = base / "sdk1"
            sdk2 = base / "sdk2"
            sdk1.mkdir()
            sdk2.mkdir()
            cfg = AppConfig(sdk_search_paths=[sdk1], default_sdk=sdk1, colors={"title": "red"})

            self.assertFalse(add_sdk_search_path(cfg, str(sdk1))[0])  # duplicate rejected
            self.assertTrue(add_sdk_search_path(cfg, str(sdk2))[0])
            self.assertEqual(cfg.sdk_search_paths, [sdk1, sdk2])

            rows = build_config_rows(cfg)
            by_key = {r.key: r for r in rows}
            # Deleting one search path succeeds; deleting the last remaining path is blocked
            self.assertTrue(delete_or_clear_row(cfg, by_key["sdk_search_paths[1]"])[0])
            rows2 = build_config_rows(cfg)
            self.assertFalse(delete_or_clear_row(cfg, {r.key: r for r in rows2}["sdk_search_paths[0]"])[0])

            # Clearing optional & color override works; required scalars blocked
            self.assertTrue(delete_or_clear_row(cfg, by_key["default_sdk"])[0])
            self.assertIsNone(cfg.default_sdk)
            self.assertTrue(delete_or_clear_row(cfg, by_key["colors.title"])[0])
            self.assertNotIn("title", cfg.colors)
            self.assertFalse(delete_or_clear_row(cfg, by_key["default_jobs"])[0])

            # Validation errors vs warnings
            bad_cfg = AppConfig(sdk_search_paths=[], default_jobs=0, theme="invalid", example_detail_lines=99)
            errs = [iss for iss in validate_config(bad_cfg) if iss[0] == "error"]
            self.assertGreaterEqual(len(errs), 4)

            warn_cfg = AppConfig(sdk_search_paths=[base / "missing_dir"], default_jobs=10, theme="dark")
            issues = validate_config(warn_cfg)
            self.assertFalse(any(iss[0] == "error" for iss in issues))
            self.assertTrue(any(iss[0] == "warning" for iss in issues))

        # Ex commands
        self.assertEqual(parse_config_ex_command(":w"), ("save", ""))
        self.assertEqual(parse_config_ex_command(":wq"), ("save_quit", ""))
        self.assertEqual(parse_config_ex_command(":x"), ("save_quit", ""))
        self.assertEqual(parse_config_ex_command(":q"), ("quit", ""))
        self.assertEqual(parse_config_ex_command(":q!"), ("quit_force", ""))
        self.assertEqual(parse_config_ex_command(":e!"), ("reload", ""))
        self.assertEqual(parse_config_ex_command(":bad")[0], "error")

    def test_scripted_config_tui_workflow_persists_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sdk_dir = base / "sdks"
            sdk_dir.mkdir()
            cfg_file = base / ".mcx-cli" / "config.json"
            init_cfg = AppConfig(sdk_search_paths=[sdk_dir], default_sdk=None, default_jobs=10, theme="dark")
            save_config(init_cfg, config_file=cfg_file)
            loaded = load_config(config_file=cfg_file)

            notes = []
            # Script: move down/up (back to row 0: default_jobs), edit -> 20, undo (10), redo (20),
            # revert U (10), edit -> 32, attempt :q (blocked while dirty), save & exit with :x
            keys = [
                "j", "k",
                "i", "\x15", "2", "0", "\n",
                "u",
                "\x12",
                "U",
                "i", "\x15", "3", "2", "\n",
                ":", "q", "\n",
                ":", "x", "\n",
            ]
            rc = _run_config_tui(_ScriptedScreen(keys), loaded, cfg_file, exit_notes=notes)
            self.assertEqual(rc, 0)
            self.assertEqual(len(notes), 1)

            reloaded = load_config(config_file=cfg_file)
            self.assertEqual(reloaded.default_jobs, 32)
            raw_json = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertEqual(raw_json["default_jobs"], 32)

    def test_cmd_config_non_interactive_and_cli_subcommand(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sdk_dir = base / "sdks"
            sdk_dir.mkdir()
            cfg_file = base / "config.json"
            save_config(AppConfig(sdk_search_paths=[sdk_dir], default_jobs=16), config_file=cfg_file)

            buf_path = io.StringIO()
            with redirect_stdout(buf_path):
                rc1 = cmd_config(config_file=cfg_file, path_only=True)
            self.assertEqual(rc1, 0)
            self.assertEqual(buf_path.getvalue().strip(), str(cfg_file))

            buf_show = io.StringIO()
            with redirect_stdout(buf_show):
                rc2 = cmd_config(config_file=cfg_file, show_only=True)
            self.assertEqual(rc2, 0)
            self.assertIn("-j16", buf_show.getvalue())
            self.assertIn(str(sdk_dir), buf_show.getvalue())

        res_help = subprocess.run(
            [sys.executable, "-m", "mcx_cli", "config", "--help"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_help.returncode, 0)
        res_path = subprocess.run(
            [sys.executable, "-m", "mcx_cli", "config", "--path"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_path.returncode, 0)
        self.assertTrue(res_path.stdout.strip().endswith("config.json"))

    def test_cursor_navigation_does_not_trigger_validation_or_sdk_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sdk_dir = base / "sdks"
            sdk_dir.mkdir()
            cfg_file = base / "config.json"
            save_config(AppConfig(sdk_search_paths=[sdk_dir], default_jobs=10), config_file=cfg_file)
            loaded = load_config(config_file=cfg_file)

            with patch("mcx_cli.config_tui.discover_sdks") as mock_discover, patch(
                "mcx_cli.config_tui.validate_config", wraps=validate_config
            ) as mock_validate:
                # 1. Pure navigation + :q must perform zero validation and zero SDK scans
                rc_nav = _run_config_tui(
                    _ScriptedScreen(["j", "j", "k", "j", "k", ":", "q", "\n"]),
                    loaded,
                    cfg_file,
                )
                self.assertEqual(rc_nav, 0)
                self.assertEqual(mock_discover.call_count, 0)
                self.assertEqual(mock_validate.call_count, 0)

                # 2. Editing + saving with :x validates once on save, never scans SDKs
                rc_save = _run_config_tui(
                    _ScriptedScreen(["j", "k", "i", "\x15", "1", "6", "\n", ":", "x", "\n"]),
                    loaded,
                    cfg_file,
                )
                self.assertEqual(rc_save, 0)
                self.assertEqual(mock_discover.call_count, 0)
                self.assertEqual(mock_validate.call_count, 1)


if __name__ == "__main__":
    unittest.main()
