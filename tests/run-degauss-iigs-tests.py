#!/usr/bin/env python3
"""Check IIgs slot assignment and the exact mount words Main sends to the FPGA."""

from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
disk = (root / "support/a2/iigs_disk.cpp").read_text()
io = (root / "user_io.cpp").read_text()
kind = disk.index("static int slot_kind(")
notify = io.index("// IIgs uses bit 7", io.index("int user_io_file_mount("))
source = r"""
#include <cassert>
#include <cstdint>
static int family;
static int a2_core_kind() { return family; }
static bool is_iigs() { return family == 1; }
static int bits, word;
#define UIO_SET_SDSTAT 0x1c
static void spi_uio_cmd8(int, uint8_t data) { bits = 8; word = data; }
static void spi_uio_cmd16(int, uint16_t data) { bits = 16; word = data; }
""" + disk[kind:disk.index("\n}", kind)+2] + """
static void notify(int index, bool writable) {
""" + io[notify:io.index("return ret ?", notify)] + """
}
int main() {
    family = 1;
    int slots[] = {0,0,1,2,-1,1,2,0,0};
    int words[] = {1,2,4,8,16,32,64,256,512};
    for (int i = 0; i < 9; ++i) {
        assert(slot_kind(i) == slots[i]);
        for (int ro = 0; ro <= 1; ++ro) {
            notify(i, !ro);
            assert(word == words[i] + 128 * ro);
            assert(bits == (i < 7 ? 8 : 16));
        }
    }
    family = 2;
    assert(slot_kind(0) == 2 && slot_kind(1) == 0 && slot_kind(2) == 2);
    assert(slot_kind(5) == -1 && slot_kind(6) == -1);
    notify(7, true);
    assert(bits == 8 && word == 128);
    notify(2, false);
    assert(bits == 8 && word == 132);
}
"""
with tempfile.TemporaryDirectory() as folder:
    binary = Path(folder) / "iigs"
    subprocess.run(["c++", "-std=c++17", "-Wall", "-Wextra", "-Werror", "-x", "c++",
                    "-", "-o", binary], input=source, text=True, check=True)
    subprocess.run([binary], check=True)
