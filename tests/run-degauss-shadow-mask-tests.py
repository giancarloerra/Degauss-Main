#!/usr/bin/env python3
"""Check actual shadow mask row parsing, including the reader's untrimmed line ends."""

from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
video = (root / "video.cpp").read_text()
files = (root / "file_io.cpp").read_text()
start = video.index("static bool degauss_validate_mask_path(const char *path)\n{")
reader = files.index("#define IS_NEWLINE")
source = r"""
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <cassert>
struct fileTextReader {
    char *buffer, *pos;
    size_t size;
    ~fileTextReader() { free(buffer); }
};
bool FileOpenTextReader(fileTextReader *r, const char *text) {
    r->buffer = r->pos = strdup(text);
    r->size = strlen(text);
    return true;
}
""" + files[reader:files.index("\n}", files.index("const char *FileReadLine(", reader))+2] + "\n" + video[start:video.index("\n}",start)+2] + r"""
int main() {
    assert(degauss_validate_mask_path("v2\n1,1\n70f \n"));
    assert(degauss_validate_mask_path("2,2\r\n1,2\t \r\n3,4\r\n"));
    assert(degauss_validate_mask_path("1,1\n7\n"));
    const char *bad[] = {"70f bad", "70f,0", "70f 1", "800 ", " "};
    for (const char *row : bad) {
        char text[64];
        snprintf(text, sizeof text, "v2\n1,1\n%s\n", row);
        assert(!degauss_validate_mask_path(text));
    }
    assert(!degauss_validate_mask_path("2,1\n1 \n"));
}
"""
with tempfile.TemporaryDirectory() as folder:
    binary = Path(folder) / "mask-test"
    subprocess.run(["c++", "-std=c++17", "-Wall", "-Wextra", "-Werror", "-x", "c++",
                    "-", "-o", binary], input=source, text=True, check=True)
    subprocess.run([binary], check=True)
