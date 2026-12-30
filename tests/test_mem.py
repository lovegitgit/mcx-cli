"""Automated regression tests for mcx_cli.linker and mcx_cli.mem_tui."""

import curses
import os
import stat
import tempfile
import unittest
from pathlib import Path

from mcx_cli.linker import (
    HardwareConstraints,
    MemoryBlock,
    MemoryRegion,
    mark_initial_chip_bounds,
    parse_linker_file,
    save_linker_file,
    validate_layout,
    validate_region_attr,
)
from mcx_cli.mem_tui import (
    _CELL_SPECS,
    _TABLE_HEADER,
    _run_mem_tui,
    apply_cell_edit,
    cmd_mem,
    parse_ex_command,
)
from mcx_cli.project import ProjectMeta


class _ScriptedScreen:
    """Minimal headless curses screen stub for scripted _run_mem_tui tests."""

    def __init__(self, keys):
        self._keys = list(keys)

    def getmaxyx(self):
        return (32, 128)

    def erase(self):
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


class LinkerAndMemTuiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_curses = (
            curses.set_escdelay,
            curses.start_color,
            curses.use_default_colors,
            curses.init_pair,
            curses.color_pair,
            curses.curs_set,
        )
        curses.set_escdelay = lambda _v: None
        curses.start_color = lambda: None
        curses.use_default_colors = lambda: None
        curses.init_pair = lambda _i, _f, _b: None
        curses.color_pair = lambda _n: 0
        curses.curs_set = lambda _v: 0

    def tearDown(self) -> None:
        (
            curses.set_escdelay,
            curses.start_color,
            curses.use_default_colors,
            curses.init_pair,
            curses.color_pair,
            curses.curs_set,
        ) = self._orig_curses

    def test_table_layout_columns_aligned(self):
        self.assertEqual(_CELL_SPECS["attr"], (26, 4))
        self.assertEqual(_CELL_SPECS["origin"], (31, 10))
        self.assertEqual(_CELL_SPECS["length"], (43, 10))
        self.assertEqual(_CELL_SPECS["end"], (55, 10))
        self.assertIn("Region", _TABLE_HEADER)

    def test_parse_define_provide_and_ternary(self):
        ld_text = """\
#define FLASH_BASE 0x00000000
#define OPT_FLAG 1
#define MACRO_FN(x) ((x) + 1)
PROVIDE(APP_OFFSET = 0x400);
m_start = FLASH_BASE + APP_OFFSET;
m_sz = DEFINED(OPT_FLAG) ? 0x10000 : 0x8000;
MEMORY
{
  m_text (RX) : ORIGIN = m_start, LENGTH = m_sz
}
SECTIONS
{
  .text : { *(.text*) } > m_text
}
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            proj = Path(tmpdir)
            ld_p = proj / "linker.ld"
            ld_p.write_text(ld_text, encoding="utf-8")
            doc = parse_linker_file(ld_p, proj)
            self.assertEqual(len(doc.regions), 1)
            r = doc.regions[0]
            self.assertEqual(r.origin, 0x00000400)
            self.assertEqual(r.length, 0x00010000)

    def test_line_preserving_save_no_bak_crlf_mode_and_elf_cleanup(self):
        ld_lf = (
            "MEMORY\n"
            "{\n"
            "  /* keep header comment */\n"
            "#if USE_ROM\n"
            "  m_interrupts          (RX)  : ORIGIN = 0x00000000, LENGTH = 0x00000400\n"
            "#endif\n"
            "  m_text                (RX)  : ORIGIN = 0x00000400, LENGTH = 0x00020000\n"
            "  /* trailing comment */\n"
            "}\n"
            "SECTIONS\n"
            "{\n"
            "  .text : { *(.text*) } > m_text\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            proj = Path(tmpdir)
            ld_p = proj / "linker.ld"
            ld_p.write_bytes(ld_lf.replace("\n", "\r\n").encode("utf-8"))
            os.chmod(ld_p, 0o755)

            bdir = proj / "build_debug"
            bdir.mkdir()
            elf_p = bdir / "app.elf"
            obj_p = bdir / "main.c.obj"
            elf_p.write_bytes(b"ELF")
            obj_p.write_bytes(b"OBJ")

            hw = HardwareConstraints(
                device_name="TEST",
                blocks=[MemoryBlock("flash", "PROGRAM_FLASH", 0x0, 0x200000, "Flash", "RO")],
                flash_sector_size=0x1000,
            )
            doc = parse_linker_file(ld_p, proj)
            apply_cell_edit(doc.regions[1], "length", "0x00030000")
            doc.regions.append(
                MemoryRegion(name="m_ota", attr="RX", origin=0x00040000, length=0x00010000, modified=True)
            )
            saved_path = save_linker_file(doc, proj, hw)
            self.assertEqual(saved_path, ld_p.resolve())
            self.assertFalse(Path(f"{ld_p}.bak").exists())
            self.assertFalse(elf_p.exists())
            self.assertTrue(obj_p.exists())
            self.assertEqual(stat.S_IMODE(ld_p.stat().st_mode), 0o755)

            raw_bytes = ld_p.read_bytes()
            crlf = raw_bytes.count(b"\r\n")
            lf_only = raw_bytes.count(b"\n") - crlf
            self.assertGreater(crlf, 0)
            self.assertEqual(lf_only, 0)

            saved_text = raw_bytes.decode("utf-8").replace("\r\n", "\n")
            self.assertIn("/* keep header comment */", saved_text)
            self.assertIn("#if USE_ROM", saved_text)
            self.assertIn("#endif", saved_text)
            self.assertIn("/* trailing comment */", saved_text)
            self.assertIn("m_interrupts          (RX)  : ORIGIN = 0x00000000, LENGTH = 0x00000400", saved_text)
            self.assertIn("m_text                (RX)  : ORIGIN = 0x00000400, LENGTH = 0x00030000", saved_text)
            self.assertIn("m_ota                 (RX)  : ORIGIN = 0x00040000, LENGTH = 0x00010000", saved_text)

    def test_initial_out_of_chip_allows_resize_unless_overlap_or_new_oob(self):
        ld_text = """\
MEMORY
{
  m_text                (RX)  : ORIGIN = 0x00000400, LENGTH = 0x00020000
  m_data1               (RW)  : ORIGIN = 0x20000C00, LENGTH = 0x00039400
}
SECTIONS
{
  .text : { *(.text*) } > m_text
  .data : { *(.data*) } > m_data1
}
"""
        hw = HardwareConstraints(
            device_name="KW47B42ZB7",
            blocks=[
                MemoryBlock("flash", "PROGRAM_FLASH", 0x00000000, 0x00200000, "Flash", "RO"),
                MemoryBlock("ram", "TCM_SYS", 0x20000000, 0x00038000, "RAM", "RW"),
            ],
            flash_sector_size=0x2000,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            proj = Path(tmpdir)
            ld_p = proj / "linker.ld"
            ld_p.write_text(ld_text, encoding="utf-8")

            doc = parse_linker_file(ld_p, proj)
            mark_initial_chip_bounds(doc, hw)
            self.assertFalse(doc.regions[0].initial_out_of_chip)
            self.assertTrue(doc.regions[1].initial_out_of_chip)

            # Resizing m_data1 stays WARN (does not block saving)
            apply_cell_edit(doc.regions[1], "length", "0x00038400")
            issues = validate_layout(doc, hw)
            self.assertFalse(any(i.severity == "error" for i in issues))
            save_linker_file(doc, proj, hw)

            # Pushing m_text (originally inside Flash) past 2MB MUST error & block
            doc2 = parse_linker_file(ld_p, proj)
            mark_initial_chip_bounds(doc2, hw)
            apply_cell_edit(doc2.regions[0], "length", "0x00300000")
            with self.assertRaises(ValueError):
                save_linker_file(doc2, proj, hw)

    def test_attr_validation(self):
        self.assertFalse(validate_region_attr("RS")[0])
        self.assertFalse(validate_region_attr("!")[0])
        self.assertEqual(validate_region_attr("rx"), (True, "RX"))
        self.assertEqual(validate_region_attr("!w"), (True, "!W"))

    def test_ex_commands_and_scripted_tui_workflow(self):
        self.assertEqual(parse_ex_command("w"), ("write", ""))
        self.assertEqual(parse_ex_command("wq"), ("write_quit", ""))
        self.assertEqual(parse_ex_command("x"), ("write_quit_if_dirty", ""))
        self.assertEqual(parse_ex_command("q"), ("quit", ""))
        self.assertEqual(parse_ex_command("q!"), ("quit_force", ""))
        self.assertEqual(parse_ex_command("e!"), ("reload", ""))

        ld_text = """\
MEMORY
{
  m_interrupts          (RX)  : ORIGIN = 0x00000000, LENGTH = 0x00000400
  m_text                (RX)  : ORIGIN = 0x00000400, LENGTH = 0x00020000
}
SECTIONS
{
  .text : { *(.text*) } > m_text
}
"""
        hw = HardwareConstraints(
            device_name="TEST",
            blocks=[MemoryBlock("flash", "FLASH", 0x0, 0x200000, "Flash", "RO")],
            flash_sector_size=0x1000,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            proj = Path(tmpdir)
            ld_p = proj / "linker.ld"
            ld_p.write_text(ld_text, encoding="utf-8")
            bdir = proj / "build_debug"
            bdir.mkdir()
            elf_p = bdir / "app.elf"
            meta = ProjectMeta(root=proj, export_type="standalone", board="kw47loc")

            # 1. ':x' when clean exits immediately without rewriting file or deleting ELF
            elf_p.write_bytes(b"ELF_CLEAN")
            notes_clean = []
            rc = _run_mem_tui(
                _ScriptedScreen([":", "x", "\n"]),
                meta, hw, [ld_p], ld_p, exit_notes=notes_clean,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(notes_clean, [])
            self.assertTrue(elf_p.exists())

            # 2. Edit + 'U' revert + 'u' rescue + ':e!' disk reload + ':q' exit
            rc2 = _run_mem_tui(
                _ScriptedScreen([
                    "j", "i", "\x15", "2", "5", "6", "K", "\x1b",
                    ":", "q", "\n",   # blocked while dirty
                    "U",              # revert all
                    "u",              # undo revert
                    ":", "e", "!", "\n",  # disk reload -> clean
                    ":", "q", "\n",
                ]),
                meta, hw, [ld_p], ld_p,
            )
            self.assertEqual(rc2, 0)
            self.assertEqual(parse_linker_file(ld_p, proj).regions[1].length, 0x20000)

            # 3. Edit + ':x' saves, cleans ELF, and exits with summary
            notes_x = []
            rc3 = _run_mem_tui(
                _ScriptedScreen([
                    "j", "i", "\x15", "1", "9", "2", "K", "\x1b",
                    ":", "x", "\n",
                ]),
                meta, hw, [ld_p], ld_p, exit_notes=notes_x,
            )
            self.assertEqual(rc3, 0)
            self.assertEqual(len(notes_x), 1)
            self.assertFalse(elf_p.exists())
            self.assertEqual(parse_linker_file(ld_p, proj).regions[1].length, 0x30000)

    def test_repo_project_blocked(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            meta = ProjectMeta(root=Path(tmpdir), export_type="repo", board="kw47loc")
            rc = cmd_mem(meta, check_only=True)
            self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
