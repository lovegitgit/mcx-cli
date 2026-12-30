import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcx_cli.ops import _format_cmd_display
from mcx_cli.toolchain import (
    build_tool_env,
    detect_armgcc_dir,
    is_valid_jlink_executable,
    parse_bash_jlink_alias,
    resolve_jlink,
)
from mcx_cli.utils import IS_WINDOWS, normalize_user_path, wsl_to_win_path


class UtilsAndToolchainTests(unittest.TestCase):
    def test_wsl_to_win_path_uppercase_drive_and_slashes(self) -> None:
        self.assertEqual(wsl_to_win_path(Path("/mnt/d/NXP/SDK"), "/"), "D:/NXP/SDK")
        self.assertEqual(wsl_to_win_path(Path("/mnt/c/Users/test"), "\\"), r"C:\Users\test")
        self.assertEqual(wsl_to_win_path(Path("d:\\Work\\proj"), "/"), "D:/Work/proj")
        self.assertEqual(wsl_to_win_path(Path("d:/Work/proj"), "\\"), r"D:\Work\proj")

    @unittest.skipIf(IS_WINDOWS, "POSIX symlink to /mnt/<drive> test")
    def test_wsl_to_win_path_resolves_symlink_into_mnt(self) -> None:
        with tempfile.TemporaryDirectory(dir="/mnt/d/Linux/github/mcx-cli") as mnt_tmp, tempfile.TemporaryDirectory() as home_tmp:
            real_proj = Path(mnt_tmp) / "real_proj"
            real_proj.mkdir()
            symlink_proj = Path(home_tmp) / "linked_proj"
            symlink_proj.symlink_to(real_proj)

            target_elf = symlink_proj / "build_debug" / "app.elf"
            win_str = wsl_to_win_path(target_elf, "\\")
            self.assertTrue(win_str.startswith("D:\\"), f"Expected D:\\..., got {win_str}")
            self.assertTrue(win_str.endswith(r"\real_proj\build_debug\app.elf"))

    def test_normalize_user_path_quotes_and_cross_os(self) -> None:
        p = normalize_user_path('  "D:\\NXP\\mcuxpresso-sdk"  ')
        if IS_WINDOWS:
            self.assertEqual(str(p).replace("\\", "/"), "D:/NXP/mcuxpresso-sdk")
        else:
            self.assertEqual(p, Path("/mnt/d/NXP/mcuxpresso-sdk"))

    def test_detect_armgcc_dir_supports_newer_versions_and_aarch64(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            exe_name = "arm-none-eabi-gcc.exe" if IS_WINDOWS else "arm-none-eabi-gcc"
            old_tc = fake_home / "opt" / "arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi"
            new_tc = fake_home / "opt" / "arm-gnu-toolchain-15.1.rel1-aarch64-arm-none-eabi"
            for tc in (old_tc, new_tc):
                (tc / "bin").mkdir(parents=True)
                gcc = tc / "bin" / exe_name
                gcc.write_text("#!/bin/sh\n", encoding="utf-8")
                gcc.chmod(0o755)

            with patch.dict(os.environ, {"ARMGCC_DIR": ""}, clear=False):
                detected = detect_armgcc_dir(home_dir=fake_home)
            self.assertEqual(detected, new_tc)

    def test_jlink_rejects_openjdk_jlink_and_supports_bashrc_alias(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_jdk_jlink = root / "jlink"
            fake_jdk_jlink.write_text("#!/bin/sh\n", encoding="utf-8")
            fake_jdk_jlink.chmod(stat.S_IRWXU)
            self.assertFalse(is_valid_jlink_executable(fake_jdk_jlink))

            real_jlink = root / "JLink.exe"
            real_jlink.write_text("MZ", encoding="utf-8")
            real_jlink.chmod(stat.S_IRWXU)
            self.assertTrue(is_valid_jlink_executable(real_jlink))

            bashrc = root / ".bashrc"
            bashrc.write_text(
                f'# user aliases\nalias ll="ls -la"\nalias jlink=\'"{real_jlink}"\'\n',
                encoding="utf-8",
            )
            self.assertEqual(parse_bash_jlink_alias(bashrc), real_jlink)

            if not IS_WINDOWS:
                with patch.dict(os.environ, {"JLINK_EXE": "", "PATH": str(root)}, clear=False), patch(
                    "mcx_cli.toolchain.shutil.which", return_value=None
                ):
                    exe_str, disp, is_win = resolve_jlink(config_jlink_path=None, bashrc_path=bashrc)
                self.assertEqual(exe_str, str(real_jlink))
                self.assertTrue(is_win)
                self.assertEqual(disp, f'"{real_jlink}"')

    def test_build_tool_env_prepends_armgcc_bin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tc = Path(tmp) / "arm-gnu-toolchain-custom"
            (tc / "bin").mkdir(parents=True)
            env = build_tool_env(jobs=16, armgcc_dir=tc)
            self.assertEqual(env["ARMGCC_DIR"], str(tc))
            self.assertEqual(env["CMAKE_BUILD_PARALLEL_LEVEL"], "16")
            self.assertEqual(env["PATH"].split(os.pathsep)[0], str(tc / "bin"))

    @unittest.skipIf(IS_WINDOWS, "POSIX shell command formatting test")
    def test_format_cmd_display_runnable_in_posix_shell_for_wsl_win_exe(self) -> None:
        cmd = _format_cmd_display(
            '"/mnt/c/Program Files/SEGGER/JLink/JLink.exe"',
            ["-device", "KW47B42ZB7", "-CommandFile", r"D:\Work\proj\flash.jlink"],
            is_win_exe=True,
        )
        self.assertIn('"/mnt/c/Program Files/SEGGER/JLink/JLink.exe"', cmd)
        self.assertIn("'D:\\Work\\proj\\flash.jlink'", cmd)


if __name__ == "__main__":
    unittest.main()
