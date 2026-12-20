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

# Exercise the actual converter and file writer, supplying only the FPGA transfer and UI.
writer = (root / "file_io.cpp").read_text()
start = writer.index("int FileWriteAdv(")
write_test = r"""
#include <cassert>
#include <cstdio>
#include <cstring>
#include <cerrno>
#include <vector>
#include <sys/stat.h>
#include "support/a2/iigs_disk.cpp"
static fileTYPE slots[16];
static const uint8_t *transfer;
static int warnings;
fileTYPE::fileTYPE() : filp(nullptr), mode(0), type(0), zip(nullptr), size(0), offset(0) {}
fileTYPE::~fileTYPE() { if (filp) fclose(filp); }
fileTYPE *get_image(int i) {return &slots[i];}
char *user_io_get_core_name(int) { static char n[]="Apple-IIgs"; return n; }
char user_io_a2_woz_enabled() {return 1;}
void InfoMessage(const char *s,int,const char*) {++warnings;printf("OSD: %s\n",s);}
void EnableIO() {}
void DisableIO() {}
uint16_t fpga_spi(uint16_t) {return 0;}
int user_io_get_width() {return 1;}
void spi_block_read(uint8_t *p,int,int n) {memcpy(p,transfer,n);}
void spi_block_write(const uint8_t *,int,int) {}
int FileCanWrite(const char *p) {return !access(p,W_OK);}
int FileReadAdv(fileTYPE *f,void *b,int n,int) {return fread(b,1,n,f->filp);}
int FileSeek(fileTYPE *f,__off64_t n,int m) {return !fseeko(f->filp,n,m);}
__off64_t FileGetSize(fileTYPE *f) {return f->size;}
/*WRITE_IMPL*/
static int mount_disk(int slot,const char *name,int &rw) {
    auto &f=slots[slot];
    f.filp=fopen(name,"r+b");
    assert(f.filp);
    assert(!fseek(f.filp,0,SEEK_END));
    f.size=ftell(f.filp);
    rw=1;
    return iigs_mount(slot,name,&f,&rw);
}
static void eject(int slot) {
    fclose(slots[slot].filp);
    slots[slot].filp=nullptr;
    iigs_unmount(slot);
}
static void write_track(int slot,bool big,size_t pos,uint8_t value, bool valid=true) {
    std::vector<uint8_t> input(big?A2_35_IMAGE_SIZE:A2_525_IMAGE_SIZE), encoded(2*1024*1024);
    for(size_t i=0;i<8192;i++)input[i]=uint8_t((value*73471u+i*19435u)*(i+19u)>>14);
    input[pos]=value;
    size_t n=big?a2_po_to_woz35(encoded.data(),encoded.size(),input.data()):
        a2_dsk_to_woz525(encoded.data(),encoded.size(),input.data());
    assert(n);
    int sent=0;
    for(size_t off=0;off+512<=n;off+=512) {
        if (a2_woz_track_for_lba(encoded.data(),n,off/512)!=0) continue;
        static uint8_t invalid[512]={};
        transfer=valid?encoded.data()+off:invalid;
        iigs_write(slot,&slots[slot],off/512,0);++sent;
    }
    assert(sent>0);
}
static int byte_at(const char *name,int at) {
    FILE *f=fopen(name,"rb"); assert(f);fseek(f,at,SEEK_SET);int ch=getc(f);fclose(f);return ch;
}
int main() {
    for(bool big:{true,false}) {
        int a=big?2:3,b=a+3,rw=1;
        const char *name=big?"test.po":"test.dsk",*alias=big?"same.po":"same.dsk";
        FILE *f=fopen(name,"wb"); assert(f);
        assert(!ftruncate(fileno(f),big?A2_35_IMAGE_SIZE:A2_525_IMAGE_SIZE));fclose(f);
        assert(!link(name,alias));
        assert(mount_disk(a,name,rw)==IIGS_HANDLED && rw);
        warnings=0;
        // Two independent snapshots of the same disk would clobber each other's saves.
        assert(mount_disk(b,alias,rw)==IIGS_REJECT && warnings);
        eject(b);
        const char *other=big?"other.po":"other.dsk";
        f=fopen(other,"wb"); assert(f);
        assert(!ftruncate(fileno(f),big?A2_35_IMAGE_SIZE:A2_525_IMAGE_SIZE));fclose(f);
        assert(mount_disk(b,other,rw)==IIGS_HANDLED && rw);
        warnings=0;
        write_track(a,big,0,23);
        write_track(b,big,0,31);
        assert(!warnings && byte_at(name,0)==23 && byte_at(other,0)==31);
        eject(a);eject(b);
        assert(mount_disk(b,alias,rw)==IIGS_HANDLED && rw);
        assert(mount_disk(a,name,rw)==IIGS_REJECT);
        eject(a);
        warnings=0;
        write_track(b,big,0,71);
        assert(!warnings && byte_at(name,0)==71);
        write_track(b,big,0,99,false);
        assert(warnings==1 && byte_at(name,0)==71);
        eject(b);
        assert(mount_disk(b,name,rw)==IIGS_HANDLED && rw);
        warnings=0;
        // A full filesystem cannot silently make a change appear saved only in RAM.
        assert(freopen("/dev/full","wb",slots[b].filp));
        write_track(b,big,0,17);
        assert(warnings==1 && byte_at(name,0)==71);
        eject(b);
    }
}
""".replace("/*WRITE_IMPL*/", writer[start:writer.index("\n}", start)+2])
with tempfile.TemporaryDirectory() as folder:
    binary = Path(folder) / "writeback"
    subprocess.run(["c++", "-std=gnu++17", "-Wall", "-Wextra", "-Werror", "-I", str(root),
                    "-x", "c++", "-", str(root / "support/a2/iigs_fmt.cpp"), "-o", binary],
                   input=write_test, text=True, check=True)
    subprocess.run([binary], cwd=folder, check=True)
