// MiSTer integration glue for the Apple IIgs and Apple //e cores. See iigs_disk.h.

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/stat.h>
#include <unistd.h>

#include "../../file_io.h"
#include "../../user_io.h"
#include "../../hardware.h"
#include "../../menu.h"

#include "iigs_fmt.h"
#include "iigs_disk.h"

// Per-slot serving state (only used for SD_TYPE_IIGS slots).
//   mode 0 = hard disk, raw blocks at hdr_off (2MG/DC42)
//   mode 1 = converted floppy, served from the in-memory WOZ buffer
static int        g_mode[16]    = {};
static int64_t    g_hdr_off[16]  = {};
static uint8_t   *g_woz[16]      = {};
static size_t     g_woz_sz[16]   = {};
// Write permission for IIgs drives, including generic SmartPort images.
static int        g_wb_ok[16]    = {};  // write-back supported (and file writable)
static bool       g_save_failed[16] = {};
// A sector can straddle two incoming blocks. Report an incomplete track
// only when its transfer ends, another track starts, or the disk is ejected.
static int        g_pending_track[16] = {}; // track + 1, or 0 when complete
// Converted-floppy write-back descriptor (mode 1):
static int        g_wb_kind[16]  = {};  // 1 = 3.5", 2 = 5.25"
static int64_t    g_wb_off[16]   = {};  // header offset within the source file
static int        g_wb_order[16] = {};  // 5.25 source order: 0 = DOS, 1 = ProDOS
static int        g_wb_nib[16]   = {};  // 5.25 source is NIB (.nib / 2MG fmt 2): persist 6656B/track
// Only a failed short-write rollback can invalidate the layout needed for retry.
static uint8_t   *g_nib_recovery[16][A2_TRACKS_525] = {};

static int eqi(const char *a, const char *b) { return a && b && !strcasecmp(a, b); }

// Which Apple II family core is running: 0 = none, 1 = Apple IIgs, 2 = Apple //e.
static int a2_core_kind(void)
{
	const char *n = user_io_get_core_name();
	if (!n) return 0;
	if (!strcasecmp(n, "Apple-IIgs")) return 1;
	if (!strcasecmp(n, "Apple-II") && user_io_a2_woz_enabled()) return 2;  // checks confstr to work out if it's an older core build (needing legacy path)
	return 0;
}

// Slot kinds: 0 = hard disk; 1 = 3.5"; 2 = 5.25". -1 = not a slot we handle.
// IIgs: S0/S1/S7/S8 SmartPort, S2/S5 3.5", S3/S6 5.25". S4 is BRAM.
//   Apple //e  (Apple-II.sv,   VDNUM=3): S0,S2 = 5.25" (Disk II drives 1/2); S1 = hard disk.
// The //e core's Disk II is the same WOZ engine as the IIgs's, so its floppy
// slots get the same treatment: native WOZ passed through, everything else
// converted to WOZ in memory.
static int slot_kind(int index)
{
	switch (a2_core_kind()) {
	case 1:
		if (index == 0 || index == 1 || index == 7 || index == 8) return 0;
		if (index == 2 || index == 5) return 1;
		if (index == 3 || index == 6) return 2;
		return -1;
	case 2:
		if (index == 1) return 0;                 // HDD (slot 7)
		if (index == 0 || index == 2) return 2;   // 5.25" drive 1 / drive 2
		return -1;
	default:
		return -1;
	}
}

int iigs_is_core(void)
{
	return a2_core_kind() != 0;
}

static void reject(const char *msg)
{
	printf("IIgs: rejecting mount: %s\n", msg);
	InfoMessage(msg, 5000, "Wrong disk for slot");
}

static void end_incomplete_track(int index)
{
	if (!g_pending_track[index]) return;
	g_pending_track[index] = 0;
	InfoMessage("Floppy track could not be decoded. Changes not saved.", 5000, "Disk write failed");
}

void iigs_unmount(int index)
{
	if (index < 0 || index >= 16) return;
	end_incomplete_track(index);
	if (g_woz[index]) { free(g_woz[index]); g_woz[index] = NULL; }
	for (auto &track : g_nib_recovery[index]) {
		free(track);
		track = nullptr;
	}
	g_woz_sz[index] = 0;
	g_hdr_off[index] = 0;
	g_mode[index] = 0;
	g_wb_ok[index] = 0;
	g_save_failed[index] = false;
	g_wb_kind[index] = 0;
	g_wb_off[index] = 0;
	g_wb_order[index] = 0;
	g_wb_nib[index] = 0;
}

// Read the entire open image into a freshly malloc'd buffer (caller frees).
static uint8_t *read_all(fileTYPE *f, size_t *out_len)
{
	size_t n = (size_t)f->size;
	uint8_t *b = (uint8_t *)malloc(n ? n : 1);
	if (!b) return NULL;
	FileSeek(f, 0, SEEK_SET);
	size_t got = 0;
	while (got < n) {
		int r = FileReadAdv(f, b + got, n - got);
		if (r <= 0) break;
		got += (size_t)r;
	}
	FileSeek(f, 0, SEEK_SET);
	if (got != n) { free(b); return NULL; }
	*out_len = n;
	return b;
}

// Build a converted WOZ for a floppy slot. Returns malloc'd buffer + size, or
// NULL on failure. kind: 1 = 3.5", 2 = 5.25".
static uint8_t *build_woz(int kind, A2SectorOrder order_525,
						  const uint8_t *raw, size_t raw_len, size_t *out_sz)
{
	// Resolve the payload (strip 2MG/DC42 header) and its order.
	const uint8_t *pay = raw;
	size_t pay_len = raw_len;
	int order_prodos = 0, order_nib = 0;

	TwoMG m;
	DC42 d;
	if (twomg_parse(raw, raw_len, &m)) {
		pay = raw + m.data_offset;
		pay_len = m.data_len;
		order_prodos = (m.format == 1);
		order_nib    = (m.format == 2);
	} else if (dc42_parse(raw, raw_len, &d)) {
		pay = raw + 84;
		pay_len = d.data_size;
		order_prodos = 1;
	} else if (raw_len == A2_NIB_IMAGE_SIZE) {
		order_nib = 1;
	} else if (raw_len == A2_525_IMAGE_SIZE) {
		order_prodos = (order_525 == A2_ORDER_PRODOS);
	}

	if (kind == 1) {
		// 3.5": need an 800K ProDOS image
		if (pay_len != A2_35_IMAGE_SIZE || order_nib) return NULL;
		size_t cap = 2 * 1024 * 1024;
		uint8_t *woz = (uint8_t *)malloc(cap);
		if (!woz) return NULL;
		size_t n = a2_po_to_woz35(woz, cap, pay);
		if (!n) { free(woz); return NULL; }
		*out_sz = n;
		return woz;
	}

	// 5.25": produce a 140K DOS-order image, then encode to WOZ
	static uint8_t dsk[A2_525_IMAGE_SIZE];
	if (order_nib) {
		if (pay_len != A2_NIB_IMAGE_SIZE) return NULL;
		size_t cap = 512 * 1024;
		uint8_t *woz = (uint8_t *)malloc(cap);
		if (!woz) return NULL;
		size_t n = a2_nib_to_woz525(woz, cap, pay);
		if (!n) { free(woz); return NULL; }
		*out_sz = n;
		return woz;
	}
	if (pay_len != A2_525_IMAGE_SIZE) return NULL;
	if (order_prodos) a2_prodos_to_dos(dsk, pay);
	else              memcpy(dsk, pay, A2_525_IMAGE_SIZE);
	size_t cap = 512 * 1024;
	uint8_t *woz = (uint8_t *)malloc(cap);
	if (!woz) return NULL;
	size_t n = a2_dsk_to_woz525(woz, cap, dsk);
	if (!n) { free(woz); return NULL; }
	*out_sz = n;
	return woz;
}

// A converted floppy saves a whole decoded track. A second writer, even a
// SmartPort unit with another name for the same file, would lose updates.
static bool iigs_writer_available(int index, fileTYPE *f)
{
	for (int i = 0; i < 9; ++i) {
		if (i == index || !g_wb_ok[i]) continue;
		FILE *other = get_image(i)->filp;
		if (!other) continue; // ejected
		struct stat a, b;
		if (!f->filp || fstat(fileno(f->filp), &a) || fstat(fileno(other), &b)) {
			reject("Could not check the mounted disk images.");
			return false;
		}
		if (a.st_dev == b.st_dev && a.st_ino == b.st_ino) {
			reject("This disk is already mounted in another drive.");
			return false;
		}
	}
	return true;
}

int iigs_mount(int index, const char *name, fileTYPE *f, int *out_writable)
{
	if (!iigs_is_core()) return IIGS_PASSTHRU;
	int kind = slot_kind(index);
	if (kind < 0) return IIGS_PASSTHRU;

	iigs_unmount(index);

	uint8_t head[128];
	memset(head, 0, sizeof(head));
	size_t hn = f->size < (int)sizeof(head) ? (size_t)f->size : sizeof(head);
	FileSeek(f, 0, SEEK_SET);
	FileReadAdv(f, head, hn);
	FileSeek(f, 0, SEEK_SET);

	const char *dot = strrchr(name, '.');
	const char *ext = dot ? dot + 1 : NULL;
	int info_wp;
	int wt = iigs_woz_info(head, hn, &info_wp);
	// The 455-block NIB length is also a valid SmartPort volume size.
	const bool is_nib = a2_core_kind() == 1 ? eqi(ext, "nib") : f->size == A2_NIB_IMAGE_SIZE;
	TwoMG m;
	int is_2mg = twomg_parse(head, f->size, &m);
	DC42 dc;
	int is_dc42 = dc42_parse(head, f->size, &dc);
	const bool iigs = a2_core_kind() == 1;
	// DiskCopy headers carry a data checksum that block writes cannot maintain.
	const bool writable = iigs ? (*out_writable && !f->zip && !(is_2mg && m.write_protected) && !is_dc42)
	                           : FileCanWrite(name);

	if (kind == 0) {
		// ----- hard-disk slot: permissive (any ProDOS-order block image) -----
		if (iigs && !is_2mg && !is_dc42 && !is_nib && wt <= 0 && f->size == A2_NIB_IMAGE_SIZE) {
			size_t size = 0;
			uint8_t *raw = read_all(f, &size);
			if (!raw) { reject("Could not read the disk image."); return IIGS_REJECT; }
			bool nib = a2_iigs_has_nib_sector(raw, size);
			free(raw);
			if (nib) { reject("NIB floppy detected. Use a 5.25\" drive."); return IIGS_REJECT; }
		}
		if (wt > 0)   { reject("Hard-disk slot needs a ProDOS block image, not a WOZ floppy."); return IIGS_REJECT; }
		if (is_nib && (!iigs || (!is_2mg && !is_dc42))) {
			reject("Hard-disk slot needs a ProDOS block image, not a .nib floppy.");
			return IIGS_REJECT;
		}
		if (is_2mg && m.format != 1) { reject("This 2MG is DOS/NIB order; not a ProDOS hard-disk image."); return IIGS_REJECT; }
		if (eqi(ext, "do") && (!iigs || (!is_2mg && !is_dc42))) {
			reject("DOS-order disk — load it in a 5.25\" drive, not a hard disk.");
			return IIGS_REJECT;
		}

		int64_t off = 0;
		if (is_2mg)       off = m.data_offset;
		else if (is_dc42) off = 84;
		if (iigs && writable && !iigs_writer_available(index, f)) return IIGS_REJECT;
		g_wb_ok[index] = writable;
		if (off == 0) {
			// Keep the existing raw disk service on the original drives.
			// New SmartPort units use the IIgs service for write-failure reporting.
			if (index != 7 && index != 8) return IIGS_PASSTHRU;
			*out_writable = writable;
			return IIGS_HANDLED;
		}

		g_mode[index]    = 0;
		g_hdr_off[index] = off;
		if (iigs) f->size = is_2mg ? m.data_len : dc.data_size;
		else if (f->size > off) f->size -= off; // preserve the Apple //e disk layout
		*out_writable = writable;
		printf("IIgs: HDD slot %d, header offset %lld, payload %lld bytes\n",
		       index, (long long)off, (long long)f->size);
		return IIGS_HANDLED;
	}

	// ----- floppy slot (kind 1 = 3.5", kind 2 = 5.25") -----
	if (wt > 0) {
		int want = (kind == 1) ? 2 : 1;
		if (wt != want) {
			reject(kind == 1 ? "That's a 5.25\" WOZ — use the 5.25\" drive."
			                 : "That's a 3.5\" WOZ — use the 3.5\" drive.");
			return IIGS_REJECT;
		}

		// A zip-backed file is a forward-only decompression stream: every
		// backward seek re-inflates from the start, which is far too slow for
		// the WOZ controller's random track access and breaks flux-timing
		// copy protection (e.g. Karateka). Load the WOZ verbatim into RAM and
		// serve from there — byte-for-byte identical, no conversion, so the
		// protection is preserved. Regular files keep fast random access via
		// the passthrough path below.
		if (f->zip) {
			size_t n = 0;
			uint8_t *buf = read_all(f, &n);
			if (!buf) { reject("Could not read the WOZ from the archive."); return IIGS_REJECT; }
			g_mode[index]   = 1;
			g_woz[index]    = buf;
			g_woz_sz[index] = n;
			g_wb_ok[index]  = 0;            // read-only: cannot write back into a zip
			f->size = (int64_t)n;
			*out_writable = 0;
			printf("IIgs: native WOZ from archive on slot %d -> RAM (%zu bytes), read-only\n", index, n);
			return IIGS_HANDLED;
		}

		if (iigs && info_wp) {
			*out_writable = 0;
			return IIGS_PASSTHRU; // native WOZ; the core also enforces INFO protection
		}
		if (iigs && writable && !iigs_writer_available(index, f)) return IIGS_REJECT;
		g_wb_ok[index] = writable;
		return IIGS_PASSTHRU;   // native WOZ on a real file: serve directly
	}

	// Need to convert. Validate geometry up front for a clear message.
	DiskClass cls = iigs_classify(head, hn, f->size, ext);
	int want_cls = (kind == 1) ? DC_FLOPPY_35 : DC_FLOPPY_525;
	if (cls != want_cls) {
		reject(kind == 1 ? "3.5\" drive needs an 800K disk image."
		                 : "5.25\" drive needs a 140K disk image.");
		return IIGS_REJECT;
	}

	size_t raw_len = 0;
	uint8_t *raw = read_all(f, &raw_len);
	if (!raw) { reject("Could not read the disk image."); return IIGS_REJECT; }

	// Determine the write-back descriptor before consuming `raw`.
	int wb_off = 0, wb_order = (kind == 1) ? 1 : 0, wb_ok = 0, wb_nib = 0;
	A2SectorOrder order_525 = A2_ORDER_UNKNOWN;
	TwoMG mm;
	if (twomg_parse(raw, raw_len, &mm)) {
		wb_off = (int)mm.data_offset;
		if (mm.format == 2)      { wb_ok = 1; wb_nib = 1; }       // NIB payload: per-track re-nibblize
		else {
			wb_ok = 1;
			if (kind == 2) {
				order_525 = (mm.format == 1) ? A2_ORDER_PRODOS : A2_ORDER_DOS;
				wb_order = order_525;
			}
		}
	} else if (dc42_probe(raw, raw_len)) {
		wb_ok = 0;                                                // DC42: read-only (stale checksum)
	} else if (raw_len == A2_NIB_IMAGE_SIZE) {
		wb_ok = 1; wb_nib = 1;                                    // .nib: per-track re-nibblize
	} else {
		wb_ok = 1;
		if (kind == 2) {
			order_525 = a2_resolve_525_order(raw, raw_len, ext);
			if (order_525 == A2_ORDER_UNKNOWN) {
				free(raw);
				reject("5.25\" conversion needs a 140K .po, .do, or .dsk image.");
				return IIGS_REJECT;
			}
			wb_order = order_525;
			printf("IIgs: 140K source order: %s\n",
			       order_525 == A2_ORDER_PRODOS ? "ProDOS" : "DOS");
		}
	}
	if (!writable) wb_ok = 0;
	if (iigs && wb_ok && !iigs_writer_available(index, f)) {
		free(raw);
		return IIGS_REJECT;
	}

	size_t woz_sz = 0;
	uint8_t *woz = build_woz(kind, order_525, raw, raw_len, &woz_sz);
	free(raw);
	if (!woz) { reject("Could not convert this disk to WOZ."); return IIGS_REJECT; }

	g_mode[index]    = 1;
	g_woz[index]     = woz;
	g_woz_sz[index]  = woz_sz;
	g_wb_ok[index]   = wb_ok;
	g_wb_kind[index] = kind;
	g_wb_off[index]  = wb_off;
	g_wb_order[index] = wb_order;
	g_wb_nib[index]  = wb_nib;
	f->size = (int64_t)woz_sz;            // core sees the WOZ size
	*out_writable = wb_ok;                // writable only if write-back is supported
	printf("IIgs: floppy slot %d converted to WOZ (%zu bytes), %s\n",
	       index, woz_sz,
	       wb_ok ? (wb_nib ? "read-write (nib write-back)" : "read-write (write-back)")
                : "read-only");
	return IIGS_HANDLED;
}

int iigs_sd_service(int disk, fileTYPE *f, int op, uint64_t lba, int sz, int ack)
{
	if (op == 2) iigs_write(disk, f, lba, ack);
	else if (op & 1) iigs_read(disk, f, lba, sz / 512, ack);
	else return -1;
	return 1;
}

// Bound translated I/O to the payload even when the final sector is short.
static int payload_bytes(const fileTYPE *f, uint64_t lba, int requested)
{
	if (f->size <= 0 || lba > ((uint64_t)f->size - 1) / 512) return 0;
	int64_t remaining = f->size - (int64_t)(lba * 512);
	return remaining < requested ? (int)remaining : requested;
}

void iigs_read(int disk, fileTYPE *f, uint64_t lba, uint32_t blks, int ack)
{
	// Serve the whole request, as the generic SD path does: the IIgs WOZ
	// controller asks for up to 32 blocks per track read. Blocks past the end
	// of the image are zero; a final partial block keeps the bytes it has
	// (WOZ1 images, e.g. Karateka, end with track data in a partial block).
	static uint8_t buf[UIO_BUFFER_SIZE];
	if (blks < 1) blks = 1;
	if (blks > sizeof(buf) / 512) blks = sizeof(buf) / 512;
	uint32_t sz = blks * 512;
	memset(buf, 0, sz);

	if (g_mode[disk] == 1) {
		uint64_t off = lba * 512;
		if (g_woz[disk] && off < g_woz_sz[disk]) {
			uint64_t n = g_woz_sz[disk] - off;
			memcpy(buf, g_woz[disk] + off, n < sz ? (size_t)n : sz);
		}
	} else {
		const int bytes = a2_core_kind() == 1 ? payload_bytes(f, lba, sz) : (int)sz;
		if (bytes &&
		    FileSeek(f, (int64_t)(lba * 512 + g_hdr_off[disk]), SEEK_SET)) {
			int r = FileReadAdv(f, buf, bytes);
			if (r < 0) memset(buf, 0, sz);
		}
	}
	EnableIO();
	spi_w(UIO_SECTOR_RD | ack);
	spi_block_write(buf, user_io_get_width(), sz);
	DisableIO();
}

void iigs_write(int disk, fileTYPE *f, uint64_t lba, int ack)
{
	uint8_t chunk[512];
	EnableIO();
	spi_w(UIO_SECTOR_WR | ack);
	spi_block_read(chunk, user_io_get_width(), 512);
	DisableIO();

	const bool iigs = a2_core_kind() == 1;
	if (iigs && !g_wb_ok[disk]) return;
	if (g_mode[disk] == 0) {
		if (!iigs) {
			// The Apple //e uses the original direct offset service.
			if (FileSeek(f, (int64_t)(lba * 512 + g_hdr_off[disk]), SEEK_SET))
				FileWriteAdv(f, chunk, 512);
			return;
		}
		// The translated offset includes a header. FileWriteAdv can refresh
		// f->size from the host file, including metadata after the payload.
		const int64_t length = f->size;
		const int bytes = payload_bytes(f, lba, 512);
		if (!bytes) return;
		if (!FileSeek(f, (int64_t)(lba * 512 + g_hdr_off[disk]), SEEK_SET) ||
		    FileWriteAdv(f, chunk, bytes) != bytes) {
			InfoMessage("Could not write the disk image. Check storage.", 5000, "Disk write failed");
		}
		f->size = length;
		return;
	}

	// Converted floppy: update the in-memory WOZ, then (if write-back is
	// supported) decode the affected track and persist it to the source image.
	uint64_t off = lba * 512;
	if (g_woz[disk] && off + 512 <= g_woz_sz[disk]) memcpy(g_woz[disk] + off, chunk, 512);
	if (!g_wb_ok[disk]) return;

	int t = a2_woz_track_for_lba(g_woz[disk], g_woz_sz[disk], (uint32_t)lba);
	if (g_pending_track[disk] && g_pending_track[disk] != t + 1) end_incomplete_track(disk);
	if (t < 0) return;   // header block (TMAP/TRKS dir) — nothing to persist

	// A track arrives block by block. Never save stale sectors from a partial
	// decode. Each save covers the whole track: only the final result persists.
	auto last_block = [&]() {
		return a2_woz_track_for_lba(g_woz[disk], g_woz_sz[disk], (uint32_t)lba + 1) != t;
	};
	auto decoded = [&](int got, int expected) {
		if (!iigs) return got > 0;  // retain Apple //e behaviour
		if (got > 0 && got == expected) {
			g_pending_track[disk] = 0;
			return true;
		}
		g_pending_track[disk] = t + 1;
		if (last_block()) end_incomplete_track(disk);
		return false;
	};
	auto save = [&](int64_t offset, uint8_t *data, int length, const uint8_t *sectors = nullptr) {
		offset += g_wb_off[disk];
		if (!iigs) {
			if (FileSeek(f, offset, SEEK_SET)) FileWriteAdv(f, data, length);
			return;
		}
		// IIgs writes a decoded track. A short write must not leave a
		// partially updated track on eject. Preserve the overwritten prefix.
		static uint8_t before[A2_NIB_TRACK_SIZE];
		if (sectors && t >= A2_TRACKS_525) return;
		auto recovery = sectors ? &g_nib_recovery[disk][t] : nullptr;
		const int fd = f->filp ? fileno(f->filp) : -1;
		ssize_t written = -1;
		if (fd >= 0 && length > 0 && length <= (int)sizeof(before) &&
		    pread64(fd, before, length, offset) == length) {
			// Reuse the track read for rollback to retain NIB addresses and gaps.
			if (sectors) {
				memcpy(data, *recovery ? *recovery : before, length);
				if (!a2_iigs_update_nib_track(data, sectors, t)) {
					if (!g_save_failed[disk]) InfoMessage("Cannot preserve the NIB track layout. Changes not saved.", 5000, "Disk write failed");
					g_save_failed[disk] = true;
					return;
				}
			}
			written = pwrite64(fd, data, length, offset);
		}
		if (written > 0 && written < length && pwrite64(fd, before, written, offset) != written) {
			if (recovery && !*recovery) {
				*recovery = (uint8_t *)malloc(length);
				if (*recovery) memcpy(*recovery, before, length);
			}
			InfoMessage("Could not restore the floppy track. Check the disk image.", 5000, "Disk write failed");
		} else if (written == length && recovery) {
			free(*recovery);
			*recovery = nullptr;
		} else if (written != length && !g_save_failed[disk]) {
			InfoMessage("Could not write the floppy image. Check storage.", 5000, "Disk write failed");
		}
		g_save_failed[disk] = written != length;
	};

	if (g_wb_kind[disk] == 1) {
		// 3.5": decode the track's ProDOS blocks, write that block range back.
		static uint8_t po[A2_35_IMAGE_SIZE];
		int base = 0, cnt = 0;
		int got = a2_woz35_decode_track(g_woz[disk], g_woz_sz[disk], t, po, &base, &cnt);
		if (decoded(got, cnt)) save((int64_t)base * 512, po + (size_t)base * 512, cnt * 512);
	} else {
		// 5.25": decode the DOS-order track and restore the detected source order.
		static uint8_t dsk[A2_525_IMAGE_SIZE];
		auto decode = iigs ? a2_iigs_decode_525_for_write : a2_woz525_decode_track;
		int got = decode(g_woz[disk], g_woz_sz[disk], t, dsk);
		if (!decoded(got, A2_SECTORS_PER_TRACK)) return;
		if (g_wb_nib[disk]) {
			if (got == A2_SECTORS_PER_TRACK) {
				static uint8_t nibtrk[A2_NIB_TRACK_SIZE];
				const uint8_t *src = dsk + (size_t)t * A2_TRACK_SIZE;
				if (!iigs) a2_dsk_track_to_nib(nibtrk, src, t);
				save((int64_t)t * A2_NIB_TRACK_SIZE, nibtrk, A2_NIB_TRACK_SIZE, iigs ? src : nullptr);
			}
		} else {
			uint8_t out[A2_TRACK_SIZE];
			const uint8_t *src = dsk + (size_t)t * A2_TRACK_SIZE;
			if (g_wb_order[disk] == 1)
				a2_dos_track_to_prodos(out, src);
			else
				memcpy(out, src, A2_TRACK_SIZE);
			save((int64_t)t * A2_TRACK_SIZE, out, A2_TRACK_SIZE);
		}
	}
}

char is_apple2()
{
	static int is_apple2_type = 0;
	if (!is_apple2_type) is_apple2_type = strcasecmp(user_io_get_core_name(1), "Apple-II") ? 2 : 1;
	return (is_apple2_type == 1);
}
