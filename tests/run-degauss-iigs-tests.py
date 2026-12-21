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
reject = io.index("if (r == IIGS_REJECT)")
rejection = io[reject:io.index("else if (r == IIGS_HANDLED)", reject)]
start = writer.index("int FileWriteAdv(")
write_test = r"""
#include <cassert>
#include <cstdio>
#include <cstring>
#include <cerrno>
#include <vector>
#include <sys/stat.h>
#include <sys/resource.h>
#include <csignal>
#include "support/a2/iigs_disk.cpp"
static fileTYPE slots[16];
static const uint8_t *transfer;
static int warnings;
// A real file limit produces the short write. Fail only the 181-byte
// restoration, then allow normal writes without remounting the floppy.
static bool fail_restore;
extern "C" ssize_t __real_pwrite64(int, const void *, size_t, off64_t);
extern "C" ssize_t __wrap_pwrite64(int fd, const void *p, size_t n, off64_t offset) {
    if(fail_restore && n==181) { errno=EIO; return -1; }
    return __real_pwrite64(fd,p,n,offset);
}
fileTYPE::fileTYPE() : filp(nullptr), mode(0), type(0), zip(nullptr), size(0), offset(0) {}
fileTYPE::~fileTYPE() { if (filp) fclose(filp); }
fileTYPE *get_image(int i) {return &slots[i];}
static char selected_core[32]="Apple-IIgs";
char *user_io_get_core_name(int) { return selected_core; }
char is_iigs() {return a2_core_kind()==1;}
char user_io_a2_woz_enabled() {return 1;}
void InfoMessage(const char *s,int,const char*) {++warnings;printf("OSD: %s\n",s);}
void EnableIO() {}
void DisableIO() {}
uint16_t fpga_spi(uint16_t) {return 0;}
int user_io_get_width() {return 1;}
void spi_block_read(uint8_t *p,int,int n) {memcpy(p,transfer,n);}
static std::vector<uint8_t> reply;
void spi_block_write(const uint8_t *p,int,int n) {reply.assign(p,p+n);}
int FileCanWrite(const char *p) {return !access(p,W_OK);}
int FileReadAdv(fileTYPE *f,void *b,int n,int) {return fread(b,1,n,f->filp);}
int FileSeek(fileTYPE *f,__off64_t n,int m) {
    if(fseeko(f->filp,n,m)) return 0;
    f->offset=ftello(f->filp);
    return 1;
}
__off64_t FileGetSize(fileTYPE *f) {
    struct stat st; assert(!fstat(fileno(f->filp),&st)); return st.st_size;
}
/*WRITE_IMPL*/
static struct { int state,done; } profile;
static auto *mgl_get() {return &profile;}
static int sd_image[16];
static void FileClose(int *slot) { *slot=0; }
static void check_rejection(int r,int index) {
    int ret=1;
    sd_image[index]=1;
    *mgl_get()={2,0};
    /*REJECT_IMPL*/
    assert(!ret && !sd_image[index]);
    // An MGL cannot continue with a missing IIgs disk, including when
    // a new SmartPort drive already owns a disk requested in slot 2.
    assert(profile.done==(a2_core_kind()==1));
}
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
static void write_track(int slot,bool big,size_t pos,uint8_t value, const char *verify=nullptr, bool valid=true) {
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
    if (verify) {
        FILE *f=fopen(verify,"rb");
        assert(f);
        std::vector<uint8_t> actual(big?12*512:A2_TRACK_SIZE);
        assert(fread(actual.data(),1,actual.size(),f)==actual.size());fclose(f);
        assert(!memcmp(actual.data(),input.data(),actual.size()));
    }
}
static int byte_at(const char *name,int at) {
    FILE *f=fopen(name,"rb"); assert(f);fseek(f,at,SEEK_SET);int ch=getc(f);fclose(f);return ch;
}
static void test_apple_iie() {
    // The IIe shares the driver, not the new IIgs drive semantics.
    strcpy(selected_core,"Apple-II");
    int rw;
    const char *name="legacy.2mg";
    std::vector<uint8_t> data(A2_525_IMAGE_SIZE), image(64+data.size()+512,0x72);
    assert(twomg_build(image.data(),image.size(),data.data(),data.size(),1)==64+data.size());
    image[19]=128;
    FILE *f=fopen(name,"wb"); assert(f);
    assert(fwrite(image.data(),1,image.size(),f)==image.size()); fclose(f);
    assert(mount_disk(1,name,rw)==IIGS_HANDLED);
    fprintf(stderr,"IIe HDD length=%lld writable=%d\n",(long long)slots[1].size,rw);
    assert(slots[1].size==(int64_t)image.size()-64 && rw==FileCanWrite(name));
    iigs_read(1,get_image(1),data.size()/512,1,0);
    assert(reply.size()==512 && reply.front()==0x72);
    eject(1);
    assert(mount_disk(0,name,rw)==IIGS_HANDLED && rw==FileCanWrite(name));
    write_track(0,false,0,29);
    assert(byte_at(name,64)==29);
    eject(0);
    assert(mount_disk(5,name,rw)==IIGS_PASSTHRU);
    eject(5);
    check_rejection(IIGS_REJECT,2); // the IIe keeps its original sequencing
    strcpy(selected_core,"Apple-IIgs");
}
static void test_iigs_nib_layout() {
    for (int slot:{3,6}) for(bool wrapped:{false,true}) {
        std::vector<uint8_t> dsk(A2_525_IMAGE_SIZE), nib(A2_NIB_IMAGE_SIZE);
        a2_dsk_to_nib(nib.data(),dsk.data());
        // Keep all address checksums valid but use volume 255 rather than 254.
        for(size_t off=0;off<nib.size();off+=416) {
            nib[off+52]^=1;
            nib[off+58]^=1;
        }
        nib[0]=0xfe; // non-default gap
        const char *name=wrapped?"custom.2mg":"custom.nib";
        std::vector<uint8_t> image(nib.size()+64);
        if(wrapped) assert(twomg_build(image.data(),image.size(),nib.data(),nib.size(),2)==image.size());
        else image=nib;
        if(wrapped) image.resize(image.size()+8192,0x72); // metadata beyond the track payload
        FILE *f=fopen(name,"wb"); assert(f);
        assert(fwrite(image.data(),1,image.size(),f)==image.size()); fclose(f);
        int rw;
        assert(mount_disk(slot,name,rw)==IIGS_HANDLED && rw);
        warnings=0;
        write_track(slot,false,0,35);
        eject(slot);
        std::vector<uint8_t> actual(image.size());
        f=fopen(name,"rb"); assert(f);
        assert(fread(actual.data(),1,actual.size(),f)==actual.size()); fclose(f);
        size_t start=wrapped?64:0;
        assert(!warnings && a2_nib_to_dsk(dsk.data(),actual.data()+start) && dsk[0]==35);
        assert(!memcmp(actual.data(),image.data(),start+70));
        assert(!memcmp(actual.data()+start+A2_NIB_TRACK_SIZE,nib.data()+A2_NIB_TRACK_SIZE,nib.size()-A2_NIB_TRACK_SIZE));
        assert(!memcmp(actual.data()+start+nib.size(),image.data()+start+nib.size(),image.size()-start-nib.size()));
        // Force a real short write inside the first sector, then allow a
        // second full save without ejecting or remounting the image.
        assert(mount_disk(slot,name,rw)==IIGS_HANDLED && rw);
        struct rlimit original;
        assert(!getrlimit(RLIMIT_FSIZE,&original));
        auto handler=signal(SIGXFSZ,SIG_IGN);
        assert(handler!=SIG_ERR);
        struct rlimit limited={start+181,original.rlim_max};
        assert(!setrlimit(RLIMIT_FSIZE,&limited));
        warnings=0;
        write_track(slot,false,0,51);
        assert(!setrlimit(RLIMIT_FSIZE,&original));
        signal(SIGXFSZ,handler);
        assert(warnings>0);
        f=fopen(name,"rb"); assert(f);
        assert(fread(image.data(),1,image.size(),f)==image.size()); fclose(f);
        assert(image==actual); // safe to eject immediately after the failed save
        assert(!g_nib_recovery[slot][0]);
        assert(!setrlimit(RLIMIT_FSIZE,&limited));
        signal(SIGXFSZ,SIG_IGN);
        fail_restore=true;
        write_track(slot,false,0,51);
        fail_restore=false;
        assert(!setrlimit(RLIMIT_FSIZE,&original));
        signal(SIGXFSZ,handler);
        assert(g_nib_recovery[slot][0]);
        warnings=0;
        write_track(slot,false,0,72);
        assert(!g_nib_recovery[slot][0]);
        eject(slot);
        f=fopen(name,"rb"); assert(f);
        assert(fread(image.data(),1,image.size(),f)==image.size()); fclose(f);
        assert(!warnings && a2_nib_to_dsk(dsk.data(),image.data()+start) && dsk[0]==72);
        assert(!memcmp(actual.data(),image.data(),start+70));
        auto expect_unmodified = [&]() {
            f=fopen(name,"wb"); assert(f);
            assert(fwrite(actual.data(),1,actual.size(),f)==actual.size()); fclose(f);
            assert(mount_disk(slot,name,rw)==IIGS_HANDLED && rw);
            warnings=0;
            write_track(slot,false,0,72);
            eject(slot);
            f=fopen(name,"rb"); assert(f);
            assert(fread(image.data(),1,image.size(),f)==image.size()); fclose(f);
            assert(warnings==1 && image==actual);
        };
        // A damaged source layout must not be replaced with a fresh template.
        actual[start+58]^=1;
        expect_unmodified();
        // A 20-byte gap fits 17 records without truncating the WOZ bitstream.
        // A save must never update just the first copy of sector zero.
        memset(actual.data()+start,0xff,A2_NIB_TRACK_SIZE);
        for(int i=0;i<17;++i)
            memcpy(actual.data()+start+i*388,nib.data()+(i%16)*416+28,388);
        assert(a2_nib_to_dsk(dsk.data(),actual.data()+start) && dsk[0]==0);
        expect_unmodified();
    }
}
static void test_iigs_525_checksums() {
    std::vector<uint8_t> input(A2_525_IMAGE_SIZE), nib(A2_NIB_IMAGE_SIZE), encoded(2*1024*1024);
    input[0]=44;
    for (bool address:{false,true}) {
        const char *name="guard.dsk";
        FILE *f=fopen(name,"wb"); assert(f);
        assert(!ftruncate(fileno(f),input.size())); fclose(f);
        int rw;
        assert(mount_disk(6,name,rw)==IIGS_HANDLED && rw);
        a2_dsk_to_nib(nib.data(),input.data());
        size_t i=0;
        while(i+3<nib.size() && memcmp(&nib[i],address?"\xd5\xaa\x96":"\xd5\xaa\xad",3)) ++i;
        assert(i+346<512);
        if(address) nib[i+10]^=1;
        else nib[i+3+342]=nib[i+3+342]==0x96?0x97:0x96;
        size_t n=a2_nib_to_woz525(encoded.data(),encoded.size(),nib.data());
        assert(n);
        // IIe and generic conversion retain the prior decoder.
        std::vector<uint8_t> legacy(input.size());
        assert(a2_woz525_decode_track(encoded.data(),n,0,legacy.data())==16);
        assert(legacy[0]==44);
        assert(a2_iigs_decode_525_for_write(encoded.data(),n,0,legacy.data())<16);
        warnings=0;
        for(size_t off=0;off+512<=n;off+=512) {
            if(a2_woz_track_for_lba(encoded.data(),n,off/512)!=0) continue;
            transfer=encoded.data()+off;
            iigs_write(6,&slots[6],off/512,0);
        }
        fprintf(stderr,"IIgs bad %s checksum: first byte %d warnings %d\n",address?"address":"data",byte_at(name,0),warnings);
        assert(warnings==1 && byte_at(name,0)==0);
        eject(6);
    }
}
static void test_native_woz_protection() {
    std::vector<uint8_t> raw(A2_35_IMAGE_SIZE), disk(2*1024*1024);
    for(int slot:{2,3}) {
        size_t n=slot==2 ? a2_po_to_woz35(disk.data(),disk.size(),raw.data())
                        : a2_dsk_to_woz525(disk.data(),disk.size(),raw.data());
        assert(n && !memcmp(disk.data()+12,"INFO",4));
        for(bool protect:{true,false}) {
            disk[22]=protect;
            uint32_t crc=woz_crc32(disk.data()+12,n-12);
            for(int i=0;i<4;++i) disk[8+i]=crc>>(8*i);
            FILE *f=fopen("pair.woz","wb"); assert(f);
            assert(fwrite(disk.data(),1,n,f)==n); fclose(f);
            int rw;
            assert(mount_disk(slot,"pair.woz",rw)==IIGS_PASSTHRU && rw==!protect);
            assert(mount_disk(slot+3,"pair.woz",rw)==(protect?IIGS_PASSTHRU:IIGS_REJECT));
            if(protect) assert(!rw);
            eject(slot+3);eject(slot);
        }
    }
}
static void test_image_integrity() {
    int rw;
    std::vector<uint8_t> data(A2_35_IMAGE_SIZE), img(2*1024*1024);
    // Use nonzero payloads across all five track speeds.
    for(size_t k=12*512;k<data.size();++k) data[k]=uint8_t((k*3391u)^(k>>9));
    size_t n=a2_po_to_woz35(img.data(),img.size(),data.data());
    assert(n);
    std::vector<uint8_t> roundtrip(data.size());
    assert(a2_woz35_to_po(roundtrip.data(),img.data(),n) && roundtrip==data);
    FILE *f=fopen("native.woz","wb"); assert(f);
    assert(fwrite(img.data(),1,n,f)==n); fclose(f);
    assert(mount_disk(2,"native.woz",rw)==IIGS_PASSTHRU && rw);
    int second=mount_disk(5,"native.woz",rw);
    eject(5);eject(2);
    assert(mount_disk(5,"native.woz",rw)==IIGS_PASSTHRU && rw);
    eject(5);
    // Change the first data field's spare byte from sector 0 to sector 1.
    // Twelve valid records, but one missing sector must prevent a track save.
    size_t i=0;
    while(i+3<n && memcmp(&img[i],"\xd5\xaa\xad\x96",4)) ++i;
    assert(i+3<n);
    img[i+3]=0x97;
    int count=a2_woz35_decode_track(img.data(),n,0,data.data(),nullptr,nullptr);
    // Corrupt the first copy's data with another legal GCR byte. It must
    // not displace the later intact sector 1, or make a track look complete.
    assert(i+4+703<=n);
    img[i+4+17]=0x97;
    int intact=a2_woz35_decode_track(img.data(),n,0,data.data(),nullptr,nullptr);
    std::vector<uint8_t> zeros(512);
    assert(intact==11 && !memcmp(&data[512],zeros.data(),512));
    img[i+3]=0x96;
    assert(a2_woz35_decode_track(img.data(),n,0,data.data(),nullptr,nullptr)==11);
    n=dc42_build(img.data(),img.size(),data.data(),data.size(),0x22,"Test");
    assert(n);
    f=fopen("disk.dc42","wb"); assert(f);
    assert(fwrite(img.data(),1,n,f)==n); fclose(f);
    for(int slot:{0,1,7,8}) {
        assert(mount_disk(slot,"disk.dc42",rw)==IIGS_HANDLED);
        uint8_t block[512]={42}; transfer=block;
        iigs_write(slot,get_image(slot),0,0);
        int byte=byte_at("disk.dc42",84);
        fprintf(stderr,"WOZ second rejected=%d unique=%d DiskCopy writable=%d byte=%d\n",
            second==IIGS_REJECT,count,rw,byte);
        assert(second==IIGS_REJECT && count==11 && !rw && !byte);
        eject(slot);
    }
}
static void test_ports() {
    const char *name="protected.2mg";
    int rw;
    // Raw HDV / PO may be exactly 455 blocks. A 2MG with trailing
    // metadata can have the same total size as a 5.25-inch NIB.
    std::vector<uint8_t> sized(A2_NIB_IMAGE_SIZE), blocks(454*512);
    std::vector<uint8_t> plain(A2_525_IMAGE_SIZE), mislabeled(A2_NIB_IMAGE_SIZE);
    a2_dsk_to_nib(mislabeled.data(),plain.data());
    // The same explicit SmartPort path may hold a genuine NIB (reject)
    // or a ProDOS container with an unusual file name (honour its header).
    const char *legacy="legacy.nib";
    FILE *legacy_file=fopen(legacy,"wb"); assert(legacy_file);
    assert(fwrite(mislabeled.data(),1,mislabeled.size(),legacy_file)==mislabeled.size());
    fclose(legacy_file);
    assert(mount_disk(0,legacy,rw)==IIGS_REJECT);
    eject(0);
    std::vector<uint8_t> renamed(64+blocks.size());
    assert(twomg_build(renamed.data(),renamed.size(),blocks.data(),blocks.size(),1)==renamed.size());
    legacy_file=fopen(legacy,"wb"); assert(legacy_file);
    assert(fwrite(renamed.data(),1,renamed.size(),legacy_file)==renamed.size());
    fclose(legacy_file);
    assert(mount_disk(0,legacy,rw)==IIGS_HANDLED && slots[0].size==(int64_t)blocks.size());
    eject(0);
    assert(!rename(legacy,"legacy.do"));
    assert(mount_disk(7,"legacy.do",rw)==IIGS_HANDLED && slots[7].size==(int64_t)blocks.size());
    eject(7);
    FILE *mis=fopen("floppy.po","wb"); assert(mis);
    assert(fwrite(mislabeled.data(),1,mislabeled.size(),mis)==mislabeled.size()); fclose(mis);
    for (int slot:{0,1,7,8}) {
        assert(mount_disk(slot,"floppy.po",rw)==IIGS_REJECT);
        eject(slot);
    }
    // A bad first address on every track must not hide the other 15 sectors.
    for(size_t t=0;t<A2_TRACKS_525;++t) mislabeled[t*A2_NIB_TRACK_SIZE+58]^=1;
    assert(a2_iigs_has_nib_sector(mislabeled.data(),mislabeled.size()));
    for (const char *path:{"disk.hdv","disk.po","disk.2mg"}) {
        if(!strcmp(path,"disk.2mg"))
            assert(twomg_build(sized.data(),sized.size(),blocks.data(),blocks.size(),1)==64+blocks.size());
        FILE *f=fopen(path,"wb"); assert(f);
        assert(fwrite(sized.data(),1,sized.size(),f)==sized.size()); fclose(f);
        for(int slot:{7,8}) {
            assert(mount_disk(slot,path,rw)==IIGS_HANDLED && rw);
            assert(slots[slot].size==(int64_t)(!strcmp(path,"disk.2mg")?blocks.size():sized.size()));
            uint8_t raw[512]={71}; transfer=raw;
            iigs_write(slot,&slots[slot],0,0);
            assert(byte_at(path,!strcmp(path,"disk.2mg")?64:0)==71);
            assert(freopen("/dev/full","wb",slots[slot].filp));
            warnings=0;
            iigs_write(slot,&slots[slot],0,0);
            assert(warnings==1);
            eject(slot);
        }
    }
    std::vector<uint8_t> data(A2_35_IMAGE_SIZE), img(data.size()+64+512,0x72);
    assert(twomg_build(img.data(),img.size(),data.data(),data.size(),1)==64+data.size());
    uint8_t block[512]; memset(block,44,sizeof(block));
    transfer=block;
    for (bool ro:{false,true}) {
        img[19]=ro?128:0;
        FILE *f=fopen(name,"wb"); assert(f);
        assert(fwrite(img.data(),1,img.size(),f)==img.size()); fclose(f);
        for(int slot:{0,1,7,8}) {
            assert(mount_disk(slot,name,rw)==IIGS_HANDLED && rw==!ro);
            fileTYPE *disk=get_image(slot);
            assert(disk->size==(int64_t)data.size());
            iigs_write(slot,disk,data.size()/512-1,0);
            assert(disk->size==(int64_t)data.size());
            assert(byte_at(name,data.size()+64-512)==(ro?0:44));
            iigs_write(slot,disk,data.size()/512,0);
            assert(byte_at(name,data.size()+64)==0x72);
            iigs_read(slot,disk,data.size()/512-1,2,0);
            assert(reply.size()==1024 && reply.front()==(ro?0:44));
            assert(std::vector<uint8_t>(reply.begin()+512,reply.end())==std::vector<uint8_t>(512));
            if(!ro) {
                check_rejection(mount_disk(5,name,rw),5);
                eject(5);
            }
            eject(slot);
        }
        assert(mount_disk(5,name,rw)==IIGS_HANDLED && rw==!ro);
        if(!ro) {
            assert(mount_disk(8,name,rw)==IIGS_REJECT);
            eject(8);
        } else {
            // Write a valid converted track: a single arbitrary block can
            // fail to decode even if the protection check is missing.
            write_track(5,true,0,44);
            transfer=block;
            assert(byte_at(name,64)==0);
        }
        eject(5);
    }
    // Original drives keep their generic service. Newly signalled drives
    // also enforce one writer and use IIgs write-failure reporting.
    FILE *raw=fopen("raw.po","wb"); assert(raw);
    assert(!ftruncate(fileno(raw),A2_35_IMAGE_SIZE)); fclose(raw);
    assert(mount_disk(1,"raw.po",rw)==IIGS_PASSTHRU && rw);
    check_rejection(mount_disk(7,"raw.po",rw),7);
    eject(1);eject(7);
    assert(mount_disk(7,"raw.po",rw)==IIGS_HANDLED && rw);
    iigs_read(7,get_image(7),0,1,0);
    assert(reply.size()==512 && reply[0]==0);
    check_rejection(mount_disk(2,"raw.po",rw),2);
    eject(7);eject(2);
    assert(mount_disk(2,"raw.po",rw)==IIGS_HANDLED && rw);
    assert(mount_disk(7,"raw.po",rw)==IIGS_REJECT);
    eject(2);eject(7);
    // Only the last byte belongs to the volume, not the trailing metadata.
    data.resize(513); data.back()=73;
    img.assign(64+data.size()+512,0x72);
    assert(twomg_build(img.data(),img.size(),data.data(),data.size(),1)==64+data.size());
    FILE *partial=fopen(name,"wb"); assert(partial);
    assert(fwrite(img.data(),1,img.size(),partial)==img.size()); fclose(partial);
    assert(mount_disk(7,name,rw)==IIGS_HANDLED && rw);
    iigs_read(7,get_image(7),1,1,0);
    std::vector<uint8_t> expected(512); expected[0]=73;
    assert(reply==expected);
    iigs_write(7,get_image(7),1,0);
    assert(byte_at(name,576)==44 && byte_at(name,577)==0x72);
    eject(7);
}
int main() {
    test_apple_iie();
    test_iigs_nib_layout();
    test_native_woz_protection();
    test_image_integrity();
    test_iigs_525_checksums();
    test_ports();
    for(bool big:{true,false}) {
        int a=big?2:3,b=a+3,rw=1;
        const char *name=big?"test.po":"test.dsk",*alias=big?"same.po":"same.dsk";
        FILE *f=fopen(name,"wb"); assert(f);
        assert(!ftruncate(fileno(f),big?A2_35_IMAGE_SIZE:A2_525_IMAGE_SIZE));fclose(f);
        assert(!link(name,alias));
        assert(mount_disk(a,name,rw)==IIGS_HANDLED && rw);
        warnings=0;
        // Two independent snapshots of the same disk would clobber each other's saves.
        check_rejection(mount_disk(b,alias,rw),b);
        assert(warnings);
        eject(b);
        const char *other=big?"other.po":"other.dsk";
        f=fopen(other,"wb"); assert(f);
        assert(!ftruncate(fileno(f),big?A2_35_IMAGE_SIZE:A2_525_IMAGE_SIZE));fclose(f);
        assert(mount_disk(b,other,rw)==IIGS_HANDLED && rw);
        warnings=0;
        write_track(a,big,0,23,name);
        write_track(b,big,0,31,other);
        assert(!warnings && byte_at(name,0)==23 && byte_at(other,0)==31);
        // Stop part way through track zero. Its first two blocks no longer
        // decode as a complete track. Warn once on eject, not during transfer.
        uint8_t interrupted[512]={};
        transfer=interrupted;
        iigs_write(b,&slots[b],3,0);
        iigs_write(b,&slots[b],4,0);
        assert(!warnings);
        eject(a);eject(b);
        assert(warnings==1 && byte_at(other,0)==31);
        assert(mount_disk(b,alias,rw)==IIGS_HANDLED && rw);
        assert(mount_disk(a,name,rw)==IIGS_REJECT);
        eject(a);
        warnings=0;
        write_track(b,big,0,71,name);
        assert(!warnings && byte_at(name,0)==71);
        // Stop the write after 181 bytes. Even without a retry, a fresh
        // reader must see the entire original track, not a mixed image.
        std::vector<uint8_t> before(big?12*512:A2_TRACK_SIZE), after(before.size());
        f=fopen(name,"rb"); assert(f);
        assert(fread(before.data(),1,before.size(),f)==before.size()); fclose(f);
        struct rlimit original;
        assert(!getrlimit(RLIMIT_FSIZE,&original));
        auto handler=signal(SIGXFSZ,SIG_IGN);
        assert(handler!=SIG_ERR);
        struct rlimit limited={181,original.rlim_max};
        assert(!setrlimit(RLIMIT_FSIZE,&limited));
        write_track(b,big,0,51);
        assert(!setrlimit(RLIMIT_FSIZE,&original));
        signal(SIGXFSZ,handler);
        f=fopen(name,"rb"); assert(f);
        assert(fread(after.data(),1,after.size(),f)==after.size()); fclose(f);
        assert(warnings==1 && before==after);
        warnings=0;
        // Retry the failed data, not the old contents restored above.
        write_track(b,big,0,51,name);
        assert(!warnings);
        write_track(b,big,0,99,nullptr,false);
        assert(warnings==1 && byte_at(name,0)==51);
        eject(b);
        assert(mount_disk(b,name,rw)==IIGS_HANDLED && rw);
        warnings=0;
        // A full filesystem cannot silently make a change appear saved only in RAM.
        assert(freopen("/dev/full","wb",slots[b].filp));
        // A save can fail before the last block arrives. Check the very
        // first complete decode, then finish the track without popup spam.
        uint8_t first[512];
        memcpy(first,g_woz[b]+1536,512);
        transfer=first;
        iigs_write(b,&slots[b],3,0);
        assert(warnings==1);
        write_track(b,big,0,17);
        assert(warnings==1 && byte_at(name,0)==51);
        eject(b);
    }
}
""".replace("/*WRITE_IMPL*/", writer[start:writer.index("\n}", start)+2]).replace("/*REJECT_IMPL*/", rejection)
with tempfile.TemporaryDirectory() as folder:
    binary = Path(folder) / "writeback"
    subprocess.run(["c++", "-std=gnu++17", "-Wall", "-Wextra", "-Werror", "-I", str(root),
                    "-Wl,--wrap=pwrite64", "-x", "c++", "-", str(root / "support/a2/iigs_fmt.cpp"), "-o", binary],
                   input=write_test, text=True, check=True)
    subprocess.run([binary], cwd=folder, check=True)
