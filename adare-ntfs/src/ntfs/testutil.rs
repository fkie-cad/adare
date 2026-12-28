//! Test-only builders for hand-made NTFS structures and a tiny synthetic volume.

use super::attr::*;
use super::index::{IE_LAST, IE_SUBNODE};
use super::record::{FR_DIRECTORY, FR_IN_USE};

/// A repeatable random number generator (xorshift64*).
pub struct Rng(pub u64);
impl Rng {
    #[allow(clippy::should_implement_trait)]
    pub fn next(&mut self) -> u64 {
        self.0 ^= self.0 >> 12;
        self.0 ^= self.0 << 25;
        self.0 ^= self.0 >> 27;
        self.0.wrapping_mul(0x2545_F491_4F6C_DD1D)
    }
    pub fn below(&mut self, n: u64) -> u64 {
        if n == 0 {
            0
        } else {
            self.next() % n
        }
    }
}

pub fn align8(n: usize) -> usize {
    (n + 7) & !7
}
pub fn utf16(s: &str) -> Vec<u8> {
    s.encode_utf16().flat_map(|u| u.to_le_bytes()).collect()
}
pub fn w16(b: &mut [u8], o: usize, v: u16) {
    b[o..o + 2].copy_from_slice(&v.to_le_bytes());
}
pub fn w32(b: &mut [u8], o: usize, v: u32) {
    b[o..o + 4].copy_from_slice(&v.to_le_bytes());
}
pub fn w64(b: &mut [u8], o: usize, v: u64) {
    b[o..o + 8].copy_from_slice(&v.to_le_bytes());
}
pub fn mref(rec: u64, seq: u16) -> u64 {
    rec | ((seq as u64) << 48)
}

#[allow(clippy::too_many_arguments)]
pub fn boot_sector(bps: u16, spc: u8, total: u64, mft_lcn: u64, mirr: u64, cpm: i8, cpi: i8, serial: u64) -> Vec<u8> {
    let mut b = vec![0u8; 512];
    b[3..11].copy_from_slice(b"NTFS    ");
    w16(&mut b, 11, bps);
    b[13] = spc;
    w64(&mut b, 0x28, total);
    w64(&mut b, 0x30, mft_lcn);
    w64(&mut b, 0x38, mirr);
    b[0x40] = cpm as u8;
    b[0x44] = cpi as u8;
    w64(&mut b, 0x48, serial);
    b[510] = 0x55;
    b[511] = 0xAA;
    b
}

/// Install a USA at `usa_off`: save every 512-byte stride tail into it and replace the tails with
/// the USN (the on-disk form of a multi-sector record).
pub fn protect(buf: &mut [u8], usa_off: usize) {
    let count = buf.len() / 512 + 1;
    if usa_off < 8 || usa_off + count * 2 > buf.len() {
        return;
    }
    w16(buf, 4, usa_off as u16);
    w16(buf, 6, count as u16);
    let usn = 0x0005u16;
    w16(buf, usa_off, usn);
    for i in 0..count - 1 {
        let t = (i + 1) * 512 - 2;
        let (a, b) = (buf[t], buf[t + 1]);
        buf[usa_off + 2 + i * 2] = a;
        buf[usa_off + 3 + i * 2] = b;
        w16(buf, t, usn);
    }
}

pub fn res_attr(ty: u32, name: &str, id: u16, value: &[u8]) -> Vec<u8> {
    let nb = utf16(name);
    let voff = align8(0x18 + nb.len());
    let len = align8(voff + value.len());
    let mut a = vec![0u8; len];
    w32(&mut a, 0, ty);
    w32(&mut a, 4, len as u32);
    a[9] = (nb.len() / 2) as u8;
    w16(&mut a, 0xA, 0x18);
    w16(&mut a, 0xE, id);
    w32(&mut a, 0x10, value.len() as u32);
    w16(&mut a, 0x14, voff as u16);
    a[0x18..0x18 + nb.len()].copy_from_slice(&nb);
    a[voff..voff + value.len()].copy_from_slice(value);
    a
}

#[allow(clippy::too_many_arguments)]
pub fn nonres_attr(
    ty: u32,
    name: &str,
    id: u16,
    flags: u16,
    start_vcn: u64,
    last_vcn: u64,
    runlist: &[u8],
    alloc: u64,
    size: u64,
    init: u64,
) -> Vec<u8> {
    let nb = utf16(name);
    let hdr = if flags & AF_COMPRESSED != 0 { 0x48 } else { 0x40 };
    let rl = align8(hdr + nb.len());
    let len = align8(rl + runlist.len());
    let mut a = vec![0u8; len];
    w32(&mut a, 0, ty);
    w32(&mut a, 4, len as u32);
    a[8] = 1;
    a[9] = (nb.len() / 2) as u8;
    w16(&mut a, 0xA, hdr as u16);
    w16(&mut a, 0xC, flags);
    w16(&mut a, 0xE, id);
    w64(&mut a, 0x10, start_vcn);
    w64(&mut a, 0x18, last_vcn);
    w16(&mut a, 0x20, rl as u16);
    if flags & AF_COMPRESSED != 0 {
        w16(&mut a, 0x22, 4);
        w64(&mut a, 0x40, size);
    }
    w64(&mut a, 0x28, alloc);
    w64(&mut a, 0x30, size);
    w64(&mut a, 0x38, init);
    a[hdr..hdr + nb.len()].copy_from_slice(&nb);
    a[rl..rl + runlist.len()].copy_from_slice(runlist);
    a
}

/// Encode `(absolute LCN or None for sparse, length)` runs as mapping pairs.
pub fn encode_runs(runs: &[(Option<u64>, u64)]) -> Vec<u8> {
    let mut out = Vec::new();
    let mut prev = 0i64;
    for &(lcn, len) in runs {
        let ln = (1..=8usize).find(|&n| n == 8 || len < 1u64 << (8 * n)).unwrap();
        match lcn {
            None => {
                out.push(ln as u8);
                out.extend_from_slice(&len.to_le_bytes()[..ln]);
            }
            Some(l) => {
                let d = l as i64 - prev;
                prev = l as i64;
                let on = (1..=8usize)
                    .find(|&n| n == 8 || (d >= -(1i64 << (8 * n - 1)) && d < (1i64 << (8 * n - 1))))
                    .unwrap();
                out.push(((on as u8) << 4) | ln as u8);
                out.extend_from_slice(&len.to_le_bytes()[..ln]);
                out.extend_from_slice(&d.to_le_bytes()[..on]);
            }
        }
    }
    out.push(0);
    out
}

pub fn fname_value(parent: u64, name: &str, ns: u8, flags: u32, alloc: u64, real: u64) -> Vec<u8> {
    let nb = utf16(name);
    let mut v = vec![0u8; 0x42 + nb.len()];
    w64(&mut v, 0, parent);
    for (i, t) in [1u64, 2, 3, 4].iter().enumerate() {
        w64(&mut v, 8 + 8 * i, *t);
    }
    w64(&mut v, 0x28, alloc);
    w64(&mut v, 0x30, real);
    w32(&mut v, 0x38, flags);
    v[0x40] = (nb.len() / 2) as u8;
    v[0x41] = ns;
    v[0x42..].copy_from_slice(&nb);
    v
}

pub fn si_value(attrs: u32) -> Vec<u8> {
    let mut v = vec![0u8; 0x48];
    for (i, t) in [111u64, 222, 333, 444].iter().enumerate() {
        w64(&mut v, 8 * i, *t);
    }
    w32(&mut v, 0x20, attrs);
    v
}

pub fn reparse_value(tag: u32, data_len: u16) -> Vec<u8> {
    let mut v = vec![0u8; 8 + data_len as usize];
    w32(&mut v, 0, tag);
    w16(&mut v, 4, data_len);
    v
}

pub fn al_entry(ty: u32, name: &str, vcn: u64, file: u64, id: u16) -> Vec<u8> {
    let nb = utf16(name);
    let len = align8(0x1A + nb.len());
    let mut e = vec![0u8; len];
    w32(&mut e, 0, ty);
    w16(&mut e, 4, len as u16);
    e[6] = (nb.len() / 2) as u8;
    e[7] = 0x1A;
    w64(&mut e, 8, vcn);
    w64(&mut e, 0x10, file);
    w16(&mut e, 0x18, id);
    e[0x1A..0x1A + nb.len()].copy_from_slice(&nb);
    e
}

/// A 1 KiB-style FILE record, USA installed (on-disk form).
pub fn file_record(num: u32, seq: u16, flags: u16, base: u64, attrs: &[Vec<u8>], size: usize) -> Vec<u8> {
    let count = size / 512 + 1;
    let mut b = vec![0u8; size];
    b[..4].copy_from_slice(b"FILE");
    w16(&mut b, 0x10, seq);
    w16(&mut b, 0x12, 1);
    w16(&mut b, 0x16, flags);
    w32(&mut b, 0x1C, size as u32);
    w64(&mut b, 0x20, base);
    w16(&mut b, 0x28, 16);
    w32(&mut b, 0x2C, num);
    let mut off = align8(0x30 + 2 * count);
    w16(&mut b, 0x14, off as u16);
    for a in attrs {
        b[off..off + a.len()].copy_from_slice(a);
        off += a.len();
    }
    assert!(off + 8 <= size, "synthetic record overflow");
    w32(&mut b, off, 0xFFFF_FFFF);
    off += 8;
    w32(&mut b, 0x18, off as u32);
    protect(&mut b, 0x30);
    b
}

pub fn index_entry(file: u64, key: Option<Vec<u8>>, flags: u8, sub: Option<u64>) -> Vec<u8> {
    let key = key.unwrap_or_default();
    let body = align8(0x10 + key.len());
    let len = body + if sub.is_some() { 8 } else { 0 };
    let mut e = vec![0u8; len];
    w64(&mut e, 0, file);
    w16(&mut e, 8, len as u16);
    w16(&mut e, 10, key.len() as u16);
    e[12] = flags;
    e[0x10..0x10 + key.len()].copy_from_slice(&key);
    if let Some(s) = sub {
        w64(&mut e, len - 8, s);
        e[12] |= IE_SUBNODE;
    }
    e
}

pub fn indx_block(vcn: u64, entries: &[Vec<u8>], size: usize, has_children: bool) -> Vec<u8> {
    let total: usize = entries.iter().map(|e| e.len()).sum();
    let count = size / 512 + 1;
    let start = align8(0x28 + 2 * count);
    let mut b = vec![0u8; size];
    b[..4].copy_from_slice(b"INDX");
    w64(&mut b, 0x10, vcn);
    w32(&mut b, 0x18, (start - 0x18) as u32);
    w32(&mut b, 0x1C, (start - 0x18 + total) as u32);
    w32(&mut b, 0x20, (size - 0x18) as u32);
    w32(&mut b, 0x24, has_children as u32);
    let mut off = start;
    for e in entries {
        b[off..off + e.len()].copy_from_slice(e);
        off += e.len();
    }
    protect(&mut b, 0x28);
    b
}

pub fn index_root_value(entries: &[Vec<u8>], has_children: bool) -> Vec<u8> {
    let total: usize = entries.iter().map(|e| e.len()).sum();
    let mut v = vec![0u8; 0x20 + total];
    w32(&mut v, 0, 0x30);
    w32(&mut v, 4, 1);
    w32(&mut v, 8, 4096);
    v[0xC] = 4;
    w32(&mut v, 0x10, 0x10);
    w32(&mut v, 0x14, 0x10 + total as u32);
    w32(&mut v, 0x18, 0x10 + total as u32);
    w32(&mut v, 0x1C, has_children as u32);
    let mut off = 0x20;
    for e in entries {
        v[off..off + e.len()].copy_from_slice(e);
        off += e.len();
    }
    v
}

fn fn_attr(parent: u64, name: &str, ns: u8, dir: bool) -> Vec<u8> {
    res_attr(
        T_FILE_NAME,
        "",
        2,
        &fname_value(parent, name, ns, if dir { 0x1000_0000 } else { 0x20 }, 0, 0),
    )
}
fn si_attr(a: u32) -> Vec<u8> {
    res_attr(T_STANDARD_INFORMATION, "", 1, &si_value(a))
}
fn data_res(name: &str, v: &[u8]) -> Vec<u8> {
    res_attr(T_DATA, name, 3, v)
}
fn ie(rec: u64, parent: u64, name: &str, ns: u8) -> Vec<u8> {
    index_entry(mref(rec, 1), Some(fname_value(parent, name, ns, 0, 0, 0)), 0, None)
}
fn ie_last(sub: Option<u64>) -> Vec<u8> {
    index_entry(0, None, IE_LAST, sub)
}

/// Layout (1 KiB clusters, 1 KiB MFT records, 4 KiB index blocks, 128 KiB image):
/// MFT at LCN 4.. (32 records; with `frag` records 0..16 at LCN 4..20 and 16..32 at LCN 100..116,
/// record 0 carrying an $ATTRIBUTE_LIST and record 15 acting as the extension record).
/// 5 = root, 16 /Windows, 17 /Windows/System32 (index root + INDX at LCN 50 + bitmap, block 1 stale),
/// 18 ntoskrnl.exe (+ hard link /link.exe; LCN 60..63, size 3000, init 2000), 19 small.txt (+ :zone),
/// 20 comp.bin (compressed), 21 wof.bin (WOF reparse, empty data), 22 orphan lost.txt, 23/24 a parent
/// cycle, 25 sparse.bin (LCN 70, hole, LCN 72), 26 LongFileName.txt (+ DOS name), 27 zzz.dll, 29 enc.bin.
pub fn synth_volume(frag: bool) -> Vec<u8> {
    let mut img = vec![0u8; 128 * 1024];
    img[..512].copy_from_slice(&boot_sector(512, 2, 256, 4, 2, 0xF6u8 as i8, 0xF4u8 as i8, 0xABCD));
    let root = mref(5, 5);
    let mut recs: Vec<Vec<u8>> = vec![vec![0u8; 1024]; 32];

    // metadata files
    let names = [
        "$MFT", "$MFTMirr", "$LogFile", "$Volume", "$AttrDef", ".", "$Bitmap", "$Boot", "$BadClus", "$Secure",
        "$UpCase", "$Extend",
    ];
    for (n, nm) in names.iter().enumerate() {
        let dir = n == 5 || n == 11;
        let mut at = vec![si_attr(FA_HIDDEN | FA_SYSTEM)];
        if n == 0 && frag {
            let al = [
                al_entry(T_STANDARD_INFORMATION, "", 0, mref(0, 1), 1),
                al_entry(T_FILE_NAME, "", 0, mref(0, 1), 2),
                al_entry(T_DATA, "", 0, mref(0, 1), 3),
                al_entry(T_DATA, "", 16, mref(15, 1), 4),
            ]
            .concat();
            at.push(res_attr(T_ATTRIBUTE_LIST, "", 5, &al));
        }
        at.push(fn_attr(root, nm, NS_WIN32_AND_DOS, dir));
        if n == 0 {
            let (rl, last) = if frag {
                (encode_runs(&[(Some(4), 16)]), 15)
            } else {
                (encode_runs(&[(Some(4), 32)]), 31)
            };
            at.push(nonres_attr(
                T_DATA,
                "",
                3,
                0,
                0,
                last,
                &rl,
                32 * 1024,
                32 * 1024,
                32 * 1024,
            ));
        }
        if n == 5 {
            // a few entries in the root node, the rest in a child block (LCN 80, bitmap bit 0)
            let e = [
                ie(5, root, ".", 1),
                ie(0, root, "$MFT", 3),
                ie(16, root, "Windows", 1),
                ie(18, root, "link.exe", 1),
                ie_last(Some(0)),
            ];
            at.push(res_attr(T_INDEX_ROOT, "$I30", 6, &index_root_value(&e, true)));
            at.push(nonres_attr(
                T_INDEX_ALLOCATION,
                "$I30",
                7,
                0,
                0,
                3,
                &encode_runs(&[(Some(80), 4)]),
                4096,
                4096,
                4096,
            ));
            at.push(res_attr(T_BITMAP, "$I30", 8, &[0x01]));
            let blk = indx_block(
                0,
                &[
                    ie(19, root, "small.txt", 1),
                    ie(20, root, "comp.bin", 1),
                    ie(21, root, "wof.bin", 1),
                    ie(25, root, "sparse.bin", 1),
                    ie(26, root, "LongFileName.txt", 1),
                    ie(26, root, "LONGFI~1.TXT", 2),
                    ie(29, root, "enc.bin", 1),
                    ie_last(None),
                ],
                4096,
                false,
            );
            img[80 * 1024..80 * 1024 + 4096].copy_from_slice(&blk);
        }
        let (seq, fl) = if n == 5 {
            (5, FR_IN_USE | FR_DIRECTORY)
        } else if dir {
            (1, FR_IN_USE | FR_DIRECTORY)
        } else {
            (1, FR_IN_USE)
        };
        recs[n] = file_record(n as u32, seq, fl, 0, &at, 1024);
    }
    for (n, r) in recs.iter_mut().enumerate().take(16).skip(12) {
        *r = if n == 15 && frag {
            let rl = encode_runs(&[(Some(100), 16)]);
            file_record(
                15,
                1,
                FR_IN_USE,
                mref(0, 1),
                &[nonres_attr(T_DATA, "", 4, 0, 16, 31, &rl, 0, 0, 0)],
                1024,
            )
        } else {
            file_record(n as u32, 1, FR_IN_USE, 0, &[], 1024)
        };
    }

    let w = mref(16, 1);
    let s32 = mref(17, 1);
    let f = |_n: u64, parent: u64, name: &str, ns: u8| fn_attr(parent, name, ns, false);
    // 16 /Windows
    recs[16] = file_record(
        16,
        1,
        FR_IN_USE | FR_DIRECTORY,
        0,
        &[
            si_attr(0x10),
            fn_attr(root, "Windows", 1, true),
            res_attr(
                T_INDEX_ROOT,
                "$I30",
                6,
                &index_root_value(&[ie(17, w, "System32", 1), ie_last(None)], false),
            ),
        ],
        1024,
    );
    // 17 /Windows/System32: a node with an in-root entry, a child block, and a stale second block
    let ia = nonres_attr(
        T_INDEX_ALLOCATION,
        "$I30",
        7,
        0,
        0,
        7,
        &encode_runs(&[(Some(50), 8)]),
        8192,
        8192,
        8192,
    );
    recs[17] = file_record(
        17,
        1,
        FR_IN_USE | FR_DIRECTORY,
        0,
        &[
            si_attr(0x10),
            fn_attr(w, "System32", 1, true),
            res_attr(
                T_INDEX_ROOT,
                "$I30",
                6,
                &index_root_value(&[ie(18, s32, "ntoskrnl.exe", 3), ie_last(Some(0))], true),
            ),
            ia,
            res_attr(T_BITMAP, "$I30", 8, &[0x01]),
        ],
        1024,
    );
    let b0 = indx_block(0, &[ie(27, s32, "zzz.dll", 1), ie_last(None)], 4096, false);
    let b1 = indx_block(4, &[ie(28, s32, "stale.dll", 1), ie_last(None)], 4096, false);
    img[50 * 1024..50 * 1024 + 4096].copy_from_slice(&b0);
    img[54 * 1024..54 * 1024 + 4096].copy_from_slice(&b1);
    // 18 ntoskrnl.exe (+ hard link)
    recs[18] = file_record(
        18,
        1,
        FR_IN_USE,
        0,
        &[
            si_attr(0x20),
            f(18, s32, "ntoskrnl.exe", 3),
            f(18, root, "link.exe", 1),
            nonres_attr(T_DATA, "", 3, 0, 0, 2, &encode_runs(&[(Some(60), 3)]), 3072, 3000, 2000),
        ],
        1024,
    );
    for i in 0..3072usize {
        img[60 * 1024 + i] = if i < 2000 { (i % 251 + 1) as u8 } else { 0xEE };
    }
    // 19 small.txt with an ADS
    recs[19] = file_record(
        19,
        1,
        FR_IN_USE,
        0,
        &[
            si_attr(0x20),
            f(19, root, "small.txt", 1),
            data_res("", b"hello"),
            data_res("zone", b"x"),
        ],
        1024,
    );
    // 20 compressed, 29 encrypted
    recs[20] = file_record(
        20,
        1,
        FR_IN_USE,
        0,
        &[
            si_attr(0x820),
            f(20, root, "comp.bin", 1),
            nonres_attr(
                T_DATA,
                "",
                3,
                AF_COMPRESSED,
                0,
                0,
                &encode_runs(&[(Some(66), 1)]),
                1024,
                100,
                100,
            ),
        ],
        1024,
    );
    recs[29] = file_record(
        29,
        1,
        FR_IN_USE,
        0,
        &[
            si_attr(0x4020),
            f(29, root, "enc.bin", 1),
            nonres_attr(
                T_DATA,
                "",
                3,
                AF_ENCRYPTED,
                0,
                0,
                &encode_runs(&[(Some(68), 1)]),
                1024,
                100,
                100,
            ),
        ],
        1024,
    );
    // 21 WOF-backed: empty unnamed data + reparse tag
    recs[21] = file_record(
        21,
        1,
        FR_IN_USE,
        0,
        &[
            si_attr(0x420),
            f(21, root, "wof.bin", 1),
            data_res("", b""),
            res_attr(T_REPARSE_POINT, "", 9, &reparse_value(TAG_WOF, 0)),
        ],
        1024,
    );
    // 31 OneDrive placeholder: cloud reparse tag, recall-on-data-access, 5000 bytes "present" as one allocated cluster run
    recs[31] = file_record(
        31,
        1,
        FR_IN_USE,
        0,
        &[
            si_attr(0x40_0420),
            f(31, root, "cloud.txt", 1),
            nonres_attr(
                T_DATA,
                "",
                3,
                AF_SPARSE,
                0,
                4,
                &encode_runs(&[(Some(74), 5)]),
                5120,
                5000,
                5000,
            ),
            res_attr(T_REPARSE_POINT, "", 9, &reparse_value(0x9000_601A, 0)),
        ],
        1024,
    );
    // 22 orphan (parent 30 is not in use)
    recs[22] = file_record(
        22,
        1,
        FR_IN_USE,
        0,
        &[si_attr(0x20), f(22, mref(30, 1), "lost.txt", 1), data_res("", b"lost")],
        1024,
    );
    // 23/24 parent cycle
    recs[23] = file_record(
        23,
        1,
        FR_IN_USE | FR_DIRECTORY,
        0,
        &[si_attr(0x10), fn_attr(mref(24, 1), "a", 1, true)],
        1024,
    );
    recs[24] = file_record(
        24,
        1,
        FR_IN_USE | FR_DIRECTORY,
        0,
        &[si_attr(0x10), fn_attr(mref(23, 1), "b", 1, true)],
        1024,
    );
    // 25 sparse
    recs[25] = file_record(
        25,
        1,
        FR_IN_USE,
        0,
        &[
            si_attr(0x220),
            f(25, root, "sparse.bin", 1),
            nonres_attr(
                T_DATA,
                "",
                3,
                AF_SPARSE,
                0,
                2,
                &encode_runs(&[(Some(70), 1), (None, 1), (Some(72), 1)]),
                3072,
                3072,
                3072,
            ),
        ],
        1024,
    );
    img[70 * 1024..71 * 1024].fill(0xAA);
    img[72 * 1024..73 * 1024].fill(0xBB);
    // 26 long + DOS name
    recs[26] = file_record(
        26,
        1,
        FR_IN_USE,
        0,
        &[
            si_attr(0x20),
            f(26, root, "LongFileName.txt", 1),
            f(26, root, "LONGFI~1.TXT", 2),
            data_res("", b"long"),
        ],
        1024,
    );
    // 27 zzz.dll
    recs[27] = file_record(
        27,
        1,
        FR_IN_USE,
        0,
        &[si_attr(0x20), f(27, s32, "zzz.dll", 1), data_res("", b"MZ")],
        1024,
    );
    let _ = FR_DIRECTORY;

    for (n, r) in recs.iter().enumerate() {
        let off = if frag && n >= 16 {
            100 * 1024 + (n - 16) * 1024
        } else {
            4 * 1024 + n * 1024
        };
        img[off..off + 1024].copy_from_slice(r);
    }
    img
}
