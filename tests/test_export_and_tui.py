import shutil
import tempfile
import unittest
from pathlib import Path

import mcx_cli.cli as cli
from mcx_cli.tui_base import fit_width, prepare_addstr_text, str_display_width


def _make_fake_sdk(base: Path) -> cli.SdkInfo:
    sdk_dir = base / "SDK_26_03_00_TEST"
    mcux = sdk_dir / "mcuxsdk"
    (mcux / "examples" / "_boards" / "frdmmcxn947").mkdir(parents=True)
    (mcux / "examples" / "_boards" / "frdmmcxn947" / "CMakeLists.txt").write_text("# board\n", encoding="utf-8")
    (mcux / "MCUX_VERSION").write_text("CURRENT_YEAR=26\nVERSION_MAJOR=03\nVERSION_MINOR=00\n", encoding="utf-8")
    ex_dir = mcux / "examples" / "demo_apps" / "hello_world"
    ex_dir.mkdir(parents=True)
    (ex_dir / "example.yml").write_text(
        "hello_world:\n"
        "  contents:\n"
        "    document:\n"
        "      name: hello_world\n"
        "      category: demo_apps\n"
        "      brief: Demo\n"
        "  boards:\n"
        "    frdmmcxn947@cm33_core0:\n"
        "      - +armgcc@debug\n"
        "      - +armgcc@release\n"
        "      - +armgcc@flexspi_nor_debug\n",
        encoding="utf-8",
    )
    sdks = cli.discover_sdks(cli.AppConfig(sdk_search_paths=[sdk_dir], default_sdk=sdk_dir))
    return sdks[0]


class ExportAndTuiTests(unittest.TestCase):
    def test_repo_and_freestanding_generate_both_sh_and_bat_scripts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sdk = _make_fake_sdk(base)
            out_dir = base / "exported_rp"
            out_dir.mkdir()
            ex = cli.ExampleInfo(
                name="hello_world",
                rel_path="examples/demo_apps/hello_world",
                category="demo_apps",
                brief="Demo",
                core_id="cm33_core0",
                board_key="frdmmcxn947@cm33_core0",
                has_sysbuild=False,
            )

            cli.write_build_scripts_for_repo_or_freestanding(
                out_dir,
                sdk,
                "frdmmcxn947",
                ex,
                "repo",
                jobs=16,
                build_config="flexspi_nor_debug",
            )

            expected_files = (
                "build_debug.sh",
                "build_release.sh",
                "build_flexspi_nor_debug.sh",
                "clean.sh",
                "build_debug.bat",
                "build_release.bat",
                "build_flexspi_nor_debug.bat",
                "clean.bat",
            )
            for fname in expected_files:
                self.assertTrue((out_dir / fname).is_file(), f"Missing {fname}")

            # Verify line endings & globbed toolchain detection + wildcard clean
            sh_bytes = (out_dir / "build_debug.sh").read_bytes()
            self.assertNotIn(b"\r\n", sh_bytes)
            self.assertIn(b"arm-gnu-toolchain-*", sh_bytes)
            self.assertIn(b'build_*', (out_dir / "clean.sh").read_bytes())

            bat_bytes = (out_dir / "build_debug.bat").read_bytes()
            self.assertIn(b"\r\n", bat_bytes)
            self.assertIn(b'build_*', (out_dir / "clean.bat").read_bytes())

    def test_enhance_standalone_scripts_updates_both_sh_and_bat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            (out_dir / "CMakeLists.txt").write_text("project(demo)\n", encoding="utf-8")
            (out_dir / "build_debug.sh").write_text(
                "#!/bin/sh\ncmake -G Ninja .\nninja 2> build_log.txt\n",
                encoding="utf-8",
            )
            (out_dir / "build_debug.bat").write_text(
                "@echo off\r\ncmake -G Ninja .\r\nninja 2> build_log.txt\r\n",
                encoding="utf-8",
            )

            cli.enhance_standalone_scripts(out_dir, jobs=20)
            sh_txt = (out_dir / "build_debug.sh").read_text(encoding="utf-8")
            bat_txt = (out_dir / "build_debug.bat").read_text(encoding="utf-8")
            self.assertIn('JOBS="${MCX_CLI_JOBS:-20}"', sh_txt)
            self.assertIn('ninja -j"$JOBS"', sh_txt)
            self.assertIn("arm-gnu-toolchain-*", sh_txt)
            self.assertIn('if "%JOBS%"=="" set "JOBS=20"', bat_txt)
            self.assertIn("ninja -j%JOBS%", bat_txt)

    @unittest.skipIf(shutil.which("git") is None, "git executable required")
    def test_export_into_non_empty_dir_skips_auto_git_add_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sdk = _make_fake_sdk(base)

            # 1. Pre-existing non-empty directory with unrelated sensitive file
            dirty_dir = base / "existing_folder"
            dirty_dir.mkdir()
            (dirty_dir / "unrelated_secret.txt").write_text("DO_NOT_COMMIT", encoding="utf-8")

            cfg = cli.AppConfig(sdk_search_paths=[sdk.path], default_sdk=sdk.path, default_jobs=8)
            rc = cli.run_export(
                board="frdmmcxn947",
                example="hello_world",
                export_type="repo",
                out_dir_arg=str(dirty_dir),
                force=True,
                cfg=cfg,
            )
            self.assertEqual(rc, 0)
            self.assertTrue((dirty_dir / ".gitignore").is_file())
            self.assertFalse((dirty_dir / ".git").exists(), "Must not auto-commit pre-existing directory files")

            # 2. Fresh empty target directory DOES initialize clean Git baseline
            fresh_dir = base / "fresh_repo_export"
            rc2 = cli.run_export(
                board="frdmmcxn947",
                example="hello_world",
                export_type="repo",
                out_dir_arg=str(fresh_dir),
                cfg=cfg,
            )
            self.assertEqual(rc2, 0)
            self.assertTrue((fresh_dir / ".git").is_dir())
            help_md_txt = (fresh_dir / "help.md").read_text(encoding="utf-8")
            self.assertIn("mcx-cli info", help_md_txt)

    def test_run_export_rejects_unsupported_build_config_early(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sdk = _make_fake_sdk(base)
            cfg = cli.AppConfig(sdk_search_paths=[sdk.path], default_sdk=sdk.path)
            rc = cli.run_export(
                board="frdmmcxn947",
                example="hello_world",
                export_type="repo",
                build_config="invalid_nonexistent_cfg",
                out_dir_arg=str(base / "out_bad"),
                cfg=cfg,
            )
            self.assertEqual(rc, 1)
            self.assertFalse((base / "out_bad").exists())

    def test_tui_base_cjk_width_and_pdcurses_compensation(self) -> None:
        self.assertEqual(str_display_width("脚本: a"), 7)
        padded = fit_width("内存", 6, pad=True)
        self.assertEqual(padded, "内存  ")
        self.assertEqual(str_display_width(padded), 6)

        # Simulated Windows PDCurses wide-char compensation adds trailing spaces up to avail budget
        win_prepared = prepare_addstr_text("中文", avail=10, is_windows=True)
        self.assertEqual(win_prepared, "中文  ")
        posix_prepared = prepare_addstr_text("中文", avail=10, is_windows=False)
        self.assertEqual(posix_prepared, "中文")


if __name__ == "__main__":
    unittest.main()
