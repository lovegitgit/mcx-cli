import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import mcx_cli.cli as cli
from mcx_cli.sdk_index import _sdk_cache_fingerprint


def _create_fake_sdk(root: Path, name: str = "SDK_26_03_00_MCXN", board: str = "frdmmcxn947") -> Path:
    sdk_dir = root / name
    mcux = sdk_dir / "mcuxsdk"
    (mcux / "examples" / "_boards" / board).mkdir(parents=True)
    (mcux / "examples" / "_boards" / board / "CMakeLists.txt").write_text("# board\n", encoding="utf-8")
    (mcux / "MCUX_VERSION").write_text("CURRENT_YEAR=26\nVERSION_MAJOR=03\nVERSION_MINOR=00\n", encoding="utf-8")

    ex_dir = mcux / "examples" / "demo_apps" / "hello_world"
    ex_dir.mkdir(parents=True)
    (ex_dir / "example.yml").write_text(
        f"hello_world:\n"
        f"  contents:\n"
        f"    document:\n"
        f"      name: hello_world\n"
        f"      category: demo_apps\n"
        f"      brief: Basic hello world example\n"
        f"  boards:\n"
        f"    {board}@cm33_core0:\n"
        f"      - +armgcc@debug\n"
        f"      - +armgcc@release\n",
        encoding="utf-8",
    )
    return sdk_dir


class ConfigAndIndexTests(unittest.TestCase):
    def test_load_config_tolerates_bad_single_field_without_losing_sdk_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / ".mcx-cli"
            cfg_file = cfg_dir / "config.json"
            sdk_root = Path(tmp) / "my_sdks"
            sdk_root.mkdir()
            cfg_dir.mkdir()
            cfg_file.write_text(
                json.dumps(
                    {
                        "sdk_search_paths": [str(sdk_root)],
                        "default_sdk": str(sdk_root),
                        "default_jobs": "auto_invalid",
                        "theme": "light",
                        "example_detail_lines": True,
                    }
                ),
                encoding="utf-8",
            )

            with patch.object(cli, "CONFIG_DIR", cfg_dir), patch.object(cli, "CONFIG_FILE", cfg_file):
                loaded = cli.load_config()

            self.assertTrue(loaded.from_file)
            self.assertEqual(loaded.sdk_search_paths, [sdk_root])
            self.assertEqual(loaded.default_sdk, sdk_root)
            self.assertEqual(loaded.theme, "light")
            self.assertEqual(loaded.default_jobs, cli.DEFAULT_JOBS)
            self.assertEqual(loaded.example_detail_lines, cli.DEFAULT_EXAMPLE_DETAIL_LINES)

    def test_run_init_partial_flags_update_non_interactively(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / ".mcx-cli"
            cfg_file = cfg_dir / "config.json"
            sdk_dir = _create_fake_sdk(Path(tmp))

            with patch.object(cli, "CONFIG_DIR", cfg_dir), patch.object(cli, "CONFIG_FILE", cfg_file):
                rc1 = cli.run_init(sdk_dirs=[str(sdk_dir)], jobs=12, theme="dark")
                self.assertEqual(rc1, 0)

                # Update only theme and jobs without passing sdk_dirs; must NOT prompt input()
                with patch("builtins.input", side_effect=AssertionError("input() must not be called")):
                    rc2 = cli.run_init(theme="auto", jobs=24)
                self.assertEqual(rc2, 0)

                updated = cli.load_config()
                self.assertEqual(updated.sdk_search_paths, [sdk_dir])
                self.assertEqual(updated.default_sdk, sdk_dir)
                self.assertEqual(updated.theme, "auto")
                self.assertEqual(updated.default_jobs, 24)

    def test_sqlite_index_invalidates_when_git_head_or_version_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdk_dir = _create_fake_sdk(Path(tmp), board="frdmmcxn947")
            mcux = sdk_dir / "mcuxsdk"
            git_dir = mcux / ".git" / "refs" / "heads"
            git_dir.mkdir(parents=True)
            (mcux / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            ref_main = git_dir / "main"
            ref_main.write_text("1111111111111111111111111111111111111111\n", encoding="utf-8")

            sdks = cli.discover_sdks(cli.AppConfig(sdk_search_paths=[sdk_dir], default_sdk=sdk_dir))
            self.assertEqual(len(sdks), 1)
            sdk = sdks[0]

            exs_before = cli.scan_examples_for_board(sdk, "frdmmcxn947")
            self.assertEqual([e.name for e in exs_before], ["hello_world"])

            # Add a nested example without touching top-level examples/ dir mtime, and advance git HEAD
            deep_ex = mcux / "examples" / "demo_apps" / "sub" / "led_blinky"
            deep_ex.mkdir(parents=True)
            (deep_ex / "example.yml").write_text(
                "led_blinky:\n"
                "  contents:\n"
                "    document:\n"
                "      name: led_blinky\n"
                "      category: demo_apps\n"
                "      brief: Blinky\n"
                "  boards:\n"
                "    frdmmcxn947@cm33_core0:\n"
                "      - +armgcc@debug\n",
                encoding="utf-8",
            )
            ref_main.write_text("2222222222222222222222222222222222222222\n", encoding="utf-8")

            exs_after = cli.scan_examples_for_board(sdk, "frdmmcxn947")
            self.assertEqual([e.name for e in exs_after], ["hello_world", "led_blinky"])

    def test_self_check_runs_on_non_kw47_sdk_and_checks_missing_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdk_dir = _create_fake_sdk(Path(tmp), name="SDK_26_03_00_MCXN947", board="frdmmcxn947")
            cfg = cli.AppConfig(sdk_search_paths=[sdk_dir], default_sdk=sdk_dir)

            with patch.object(cli, "build_tool_env", return_value={"PATH": "", "CMAKE_BUILD_PARALLEL_LEVEL": "8"}):
                rc_fail = cli.run_self_check(jobs=8, cfg=cfg)
            self.assertEqual(rc_fail, 1)
            self.assertTrue((sdk_dir / cli.INDEX_FILENAME).is_file())

    def test_cache_fingerprint_ignores_dir_st_size_and_subsecond_mtime_for_win_wsl_sharing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdk_dir = _create_fake_sdk(Path(tmp), board="frdmmcxn947")
            mcux = sdk_dir / "mcuxsdk"
            ver_file = mcux / "MCUX_VERSION"
            ver_bytes = ver_file.stat().st_size

            # Verify exact serialized format omits dir st_size and uses integer seconds
            fp = _sdk_cache_fingerprint(mcux)
            segs = fp.split("|")
            self.assertEqual(len(segs), 3)
            self.assertRegex(segs[0], r"^examples:\d+$")
            self.assertRegex(segs[1], r"^examples/_boards:\d+$")
            self.assertRegex(segs[2], rf"^MCUX_VERSION:\d+:{ver_bytes}$")

            # Simulate Windows NTFS (dir st_size=0, .125s) vs WSL2 9P (dir st_size=4096, .875s)
            def _make_stat(self_path: Path, is_win: bool) -> os.stat_result:
                if self_path.name == "MCUX_VERSION":
                    return os.stat_result((0o100644, 0, 0, 1, 0, 0, ver_bytes, 0, 1700000100.1 if is_win else 1700000100.9, 0))
                dir_sz = 0 if is_win else 4096
                mtime = 1700000200.2 if is_win else 1700000200.8
                return os.stat_result((0o040755, 0, 0, 2, 0, 0, dir_sz, 0, mtime, 0))

            with patch.object(Path, "stat", lambda p: _make_stat(p, is_win=True)):
                win_fp = _sdk_cache_fingerprint(mcux)
            with patch.object(Path, "stat", lambda p: _make_stat(p, is_win=False)):
                wsl_fp = _sdk_cache_fingerprint(mcux)
            self.assertEqual(win_fp, wsl_fp)

            # Still invalidates when MCUX_VERSION size changes or .git/HEAD advances
            ver_file.write_text(ver_file.read_text(encoding="utf-8") + "# updated\n", encoding="utf-8")
            self.assertNotEqual(_sdk_cache_fingerprint(mcux), fp)


if __name__ == "__main__":
    unittest.main()
