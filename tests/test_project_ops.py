import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcx_cli.ops import _build_jlink_args, cmd_build, cmd_clean, cmd_set_sdk, find_elf
from mcx_cli.project import ProjectMeta, load_project_meta, migrate_project_dir, write_project_meta
from mcx_cli.utils import IS_WINDOWS, normalize_user_path, wsl_to_win_path


class ProjectOpsTests(unittest.TestCase):
    def test_find_elf_prefers_newer_release_over_stale_debug_and_respects_config_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            meta = ProjectMeta(
                root=root,
                export_type="freestanding",
                elf_name="demo.elf",
                bin_name="demo.bin",
                default_build_config="debug",
            )
            dbg_elf = root / "build_debug" / "demo.elf"
            rel_elf = root / "build_release" / "demo.elf"
            nor_elf = root / "build_flexspi_nor_debug" / "demo.elf"
            for p in (dbg_elf, rel_elf, nor_elf):
                p.parent.mkdir(parents=True)
                p.write_bytes(b"\x7fELF")

            os.utime(dbg_elf, (1000, 1000))
            os.utime(rel_elf, (2000, 2000))
            os.utime(nor_elf, (3000, 3000))

            # Without --config, should automatically select the newest built ELF rather than stale build_debug
            auto_picked = find_elf(meta)
            self.assertEqual(auto_picked.resolve(), nor_elf.resolve())

            # With explicit --config, must pick that exact build_<config>
            self.assertEqual(find_elf(meta, build_config="debug").resolve(), dbg_elf.resolve())
            self.assertEqual(find_elf(meta, build_config="release").resolve(), rel_elf.resolve())

            # With non-existent --config, must fail loudly instead of silently returning build_debug
            with self.assertRaises(FileNotFoundError):
                find_elf(meta, build_config="flexspi_nor_release")

    def test_set_sdk_and_migrate_sync_build_scripts_and_vscode_presets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            new_sdk = base / "NewSDK"
            (new_sdk / "mcuxsdk" / "examples").mkdir(parents=True)

            proj = base / "kw47loc_demo_rp"
            (proj / ".vscode").mkdir(parents=True)
            (proj / "build_flexspi_nor_debug").mkdir(parents=True)

            (proj / "build_debug.sh").write_text(
                '#!/usr/bin/env bash\nSDK_ROOT="/old/sdk"\nSDK_DIR="/old/sdk/mcuxsdk"\nBOARD="kw47loc"\n',
                encoding="utf-8",
            )
            (proj / "build_debug.bat").write_text(
                '@echo off\r\nset "SDK_DIR=C:\\Old\\sdk\\mcuxsdk"\r\nset "BOARD=kw47loc"\r\n',
                encoding="utf-8",
            )
            (proj / "CMakePresets.json").write_text(
                json.dumps(
                    {
                        "version": 7,
                        "configurePresets": [
                            {"name": "debug", "toolchainFile": "C:/Old/sdk/mcuxsdk/cmake/toolchain/toolchain.cmake"}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (proj / "mcux_include.json").write_text(
                json.dumps(
                    {
                        "version": 7,
                        "configurePresets": [
                            {"name": "debug-env", "environment": {"SdkRootDirPath": "C:/Old/sdk/mcuxsdk"}}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (proj / ".vscode" / "mcuxpresso-tools.json").write_text(
                json.dumps({"sdk": {"path": r"C:\Old\sdk"}}),
                encoding="utf-8",
            )
            (proj / ".vscode" / "settings.json").write_text(
                json.dumps({"cmake.sourceDirectory": "C:/Old/sdk/mcuxsdk/examples/demo_apps/hello_world"}),
                encoding="utf-8",
            )

            meta = ProjectMeta(
                root=proj,
                export_type="repo",
                board="kw47loc",
                example_name="hello_world",
                example_rel_path="examples/demo_apps/hello_world",
                sdk_path="/old/sdk",
                sdk_mcuxsdk_dir="/old/sdk/mcuxsdk",
                elf_name="hello_world.elf",
            )
            write_project_meta(proj, meta)

            rc = cmd_set_sdk(meta, str(new_sdk), normalize_user_path)
            self.assertEqual(rc, 0)
            self.assertFalse((proj / "build_flexspi_nor_debug").exists())

            expected_mcux_fs = wsl_to_win_path((new_sdk / "mcuxsdk").resolve(), "/")
            expected_root_bs = wsl_to_win_path(new_sdk.resolve(), "\\")

            presets = json.loads((proj / "CMakePresets.json").read_text(encoding="utf-8"))
            self.assertEqual(
                presets["configurePresets"][0]["toolchainFile"],
                f"{expected_mcux_fs}/cmake/toolchain/toolchain.cmake",
            )
            inc = json.loads((proj / "mcux_include.json").read_text(encoding="utf-8"))
            self.assertEqual(
                inc["configurePresets"][0]["environment"]["SdkRootDirPath"],
                expected_mcux_fs,
            )
            tools = json.loads((proj / ".vscode" / "mcuxpresso-tools.json").read_text(encoding="utf-8"))
            self.assertEqual(tools["sdk"]["path"], expected_root_bs)
            settings = json.loads((proj / ".vscode" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(
                settings["cmake.sourceDirectory"],
                f"{expected_mcux_fs}/examples/demo_apps/hello_world",
            )

            # Also verify `migrate --sdk` updates scripts in one step
            (proj / ".mcx-project.json").unlink()
            sdk2 = base / "SecondSDK"
            (sdk2 / "mcuxsdk" / "examples").mkdir(parents=True)
            migrated_meta, created, _ = migrate_project_dir(proj, sdk_override=sdk2)
            self.assertTrue(created)
            self.assertEqual(Path(migrated_meta.sdk_path), sdk2.resolve())
            sh_txt = (proj / "build_debug.sh").read_text(encoding="utf-8")
            self.assertIn(f'SDK_DIR="{(sdk2 / "mcuxsdk").resolve()}"', sh_txt)
            reloaded = load_project_meta(proj)
            self.assertEqual(Path(reloaded.sdk_path), sdk2.resolve())

    def test_cmd_clean_removes_custom_build_config_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for dname in ("build_debug", "build_flexspi_nor_release", "build"):
                (root / dname).mkdir()
            meta = ProjectMeta(root=root, export_type="freestanding")
            rc = cmd_clean(meta)
            self.assertEqual(rc, 0)
            for dname in ("build_debug", "build_flexspi_nor_release", "build"):
                self.assertFalse((root / dname).exists())

    @unittest.skipIf(IS_WINDOWS, "POSIX build_debug.sh env pass-through test")
    def test_cmd_build_passes_detected_armgcc_env_to_script(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tc = root / "fake_tc"
            (tc / "bin").mkdir(parents=True)
            dump_file = root / "seen_armgcc.txt"
            script = root / "build_debug.sh"
            script.write_text(
                f'#!/usr/bin/env bash\nprintf "%s" "${{ARMGCC_DIR:-}}" > "{dump_file}"\n',
                encoding="utf-8",
            )
            script.chmod(0o755)
            meta = ProjectMeta(root=root, export_type="standalone", default_build_config="debug")

            with patch.dict(os.environ, {"ARMGCC_DIR": ""}, clear=False):
                rc = cmd_build(meta, reconfigure=True, armgcc_dir=tc)
            self.assertEqual(rc, 0)
            self.assertEqual(dump_file.read_text(encoding="utf-8"), str(tc))

    def test_build_jlink_args_omits_nogui_when_sn_unbound(self) -> None:
        meta = ProjectMeta(root=Path("."), export_type="standalone", jlink_device="KW47B42ZB7_M33_0")
        args_unbound = _build_jlink_args(meta, "", "flash.jlink")
        self.assertNotIn("-NoGui", args_unbound)
        self.assertNotIn("-SelectEmuBySN", args_unbound)

        args_bound = _build_jlink_args(meta, "123456789", "flash.jlink")
        self.assertIn("-SelectEmuBySN", args_bound)
        self.assertIn("123456789", args_bound)
        self.assertIn("-NoGui", args_bound)


if __name__ == "__main__":
    unittest.main()
