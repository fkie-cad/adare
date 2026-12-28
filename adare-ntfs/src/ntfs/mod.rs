//! Read-only NTFS parser. Everything except `volume.rs` and `links.rs` is a pure function over byte slices.
//! Every length / offset from disk is bounds-checked; nothing here panics, loops without a bound or
//! allocates proportionally to a disk-supplied size. No `unsafe`.

pub mod attr;
pub mod boot;
pub mod compress;
pub mod fixup;
pub mod index;
pub mod links;
pub mod record;
pub mod runlist;
#[cfg(test)]
pub(crate) mod testutil;
pub mod volume;

pub use attr::{Attr, AttrBody, AttrData, AttrListEntry, FileAttr, FileName, NonRes, ReparseInfo, StandardInfo};
pub use boot::{parse_boot, Boot};
pub use fixup::{apply_fixup, fixup_copy};
pub use index::{parse_index_root, parse_indx_block, IndexEntry, IndexNode, IndexRootInfo};
pub use record::{parse_record, parse_record_raw, Record};
pub use runlist::{decode_runlist, runs_to_byte_ranges, vcn_to_lcn, Run};
pub use volume::{FileInfo, MemVolume, ReadAt, Volume};

use std::fmt;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Error {
    BadMagic(&'static str),
    /// Update-sequence-array mismatch or malformed USA: a torn / partial multi-sector write.
    Fixup(&'static str),
    Corrupt(&'static str),
    Unsupported(&'static str),
    NotFound(String),
    Io(String),
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Error::BadMagic(s) => write!(f, "bad magic: {s}"),
            Error::Fixup(s) => write!(f, "fixup (torn write): {s}"),
            Error::Corrupt(s) => write!(f, "corrupt: {s}"),
            Error::Unsupported(s) => write!(f, "unsupported: {s}"),
            Error::NotFound(s) => write!(f, "not found: {s}"),
            Error::Io(s) => write!(f, "io: {s}"),
        }
    }
}
impl std::error::Error for Error {}
impl From<std::io::Error> for Error {
    fn from(e: std::io::Error) -> Self {
        Error::Io(e.to_string())
    }
}
pub type Result<T> = std::result::Result<T, Error>;

/// 8-byte MFT file reference: low 48 bits record number, high 16 bits sequence number.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default)]
pub struct MftRef {
    pub record: u64,
    pub seq: u16,
}
impl MftRef {
    pub fn from_raw(v: u64) -> Self {
        MftRef {
            record: v & 0x0000_FFFF_FFFF_FFFF,
            seq: (v >> 48) as u16,
        }
    }
    pub fn to_raw(self) -> u64 {
        (self.record & 0x0000_FFFF_FFFF_FFFF) | ((self.seq as u64) << 48)
    }
}

#[inline]
pub(crate) fn le16(b: &[u8], o: usize) -> u16 {
    match b.get(o..o.saturating_add(2)) {
        Some(s) => u16::from_le_bytes([s[0], s[1]]),
        None => 0,
    }
}
#[inline]
pub(crate) fn le32(b: &[u8], o: usize) -> u32 {
    match b.get(o..o.saturating_add(4)) {
        Some(s) => u32::from_le_bytes([s[0], s[1], s[2], s[3]]),
        None => 0,
    }
}
#[inline]
pub(crate) fn le64(b: &[u8], o: usize) -> u64 {
    match b.get(o..o.saturating_add(8)) {
        Some(s) => u64::from_le_bytes([s[0], s[1], s[2], s[3], s[4], s[5], s[6], s[7]]),
        None => 0,
    }
}
#[inline]
pub(crate) fn mref_at(b: &[u8], o: usize) -> MftRef {
    MftRef::from_raw(le64(b, o))
}
pub(crate) fn utf16_lossy(b: &[u8]) -> String {
    let u: Vec<u16> = b.chunks_exact(2).map(|c| u16::from_le_bytes([c[0], c[1]])).collect();
    String::from_utf16_lossy(&u)
}

#[cfg(test)]
mod tests {
    use super::testutil::*;
    use super::*;

    #[test]
    fn mftref_decode() {
        let r = MftRef::from_raw(0x0005_0000_0000_0123);
        assert_eq!(r, MftRef { record: 0x123, seq: 5 });
        assert_eq!(r.to_raw(), 0x0005_0000_0000_0123);
    }

    fn mutate(buf: &mut Vec<u8>, rng: &mut Rng) {
        if buf.is_empty() {
            return;
        }
        match rng.below(7) {
            0 => {
                let i = rng.below(buf.len() as u64) as usize;
                buf[i] ^= 1 << rng.below(8);
            }
            1 => {
                let i = rng.below(buf.len() as u64) as usize;
                buf[i] = rng.next() as u8;
            }
            2 => {
                let i = rng.below(buf.len() as u64) as usize;
                let n = (rng.below(64) as usize + 1).min(buf.len() - i);
                buf[i..i + n].fill(0);
            }
            3 => {
                let i = rng.below(buf.len() as u64) as usize;
                let n = (rng.below(16) as usize + 1).min(buf.len() - i);
                buf[i..i + n].fill(0xff);
            }
            4 => {
                let i = (rng.below(buf.len() as u64 / 4 + 1) * 4) as usize;
                let v = [0u32, 1, 0x7fff_ffff, 0xffff_ffff, 0x8000_0000, 12, 4096, 0x18, 0x40][rng.below(9) as usize];
                if i + 4 <= buf.len() {
                    buf[i..i + 4].copy_from_slice(&v.to_le_bytes());
                }
            }
            5 => {
                let n = rng.below(buf.len() as u64) as usize;
                buf.truncate(n);
            }
            _ => {
                let a = rng.below(buf.len() as u64) as usize;
                let b = rng.below(buf.len() as u64) as usize;
                let n = (rng.below(128) as usize + 1).min(buf.len() - a).min(buf.len() - b);
                let tmp: Vec<u8> = buf[a..a + n].to_vec();
                buf[b..b + n].copy_from_slice(&tmp);
            }
        }
    }

    /// Run every pure parser over `b`; the result is irrelevant, only "no panic / no hang" matters.
    fn all_parsers(b: &[u8]) {
        let _ = parse_boot(b);
        let _ = parse_record_raw(b);
        let _ = parse_record(b);
        let _ = fixup_copy(b);
        let _ = parse_indx_block(b);
        let _ = parse_index_root(b);
        let _ = decode_runlist(b, 0);
        let _ = attr::parse_attrs(b, 0, b.len());
        let _ = attr::parse_attribute_list(b);
        let _ = attr::parse_file_name(b);
        let _ = attr::parse_standard_information(b);
        let _ = attr::parse_reparse(b);
    }

    #[test]
    fn garbage_buffers_never_panic() {
        let mut rng = Rng(0x1234_5678_9abc_def1);
        for _ in 0..3000 {
            let n = rng.below(2200) as usize;
            let mut b = vec![0u8; n];
            for x in b.iter_mut() {
                *x = rng.next() as u8;
            }
            all_parsers(&b);
            // structured garbage: right magics, random rest
            if n >= 8 {
                b[..4].copy_from_slice(if rng.below(2) == 0 { b"FILE" } else { b"INDX" });
            }
            all_parsers(&b);
        }
        for n in 0..70 {
            all_parsers(&vec![0u8; n]);
            all_parsers(&vec![0xffu8; n]);
        }
    }

    #[test]
    fn mutated_valid_structures_never_panic() {
        let img = synth_volume(false);
        let rec = img[4 * 1024 + 18 * 1024..4 * 1024 + 19 * 1024].to_vec();
        let root_rec = img[4 * 1024 + 5 * 1024..4 * 1024 + 6 * 1024].to_vec();
        let indx = img[50 * 1024..50 * 1024 + 4096].to_vec();
        let boot = img[..512].to_vec();
        let mut rng = Rng(0xdead_beef_cafe_f00d);
        for it in 0..4000u32 {
            let base = [&rec, &root_rec, &indx, &boot][(it % 4) as usize];
            let mut b = base.clone();
            for _ in 0..1 + rng.below(6) {
                mutate(&mut b, &mut rng);
            }
            all_parsers(&b);
            // also with a corrected USA, so the mutation reaches the attribute / entry parsers
            if b.len() >= 0x30 && (b.starts_with(b"FILE") || b.starts_with(b"INDX")) {
                let off = if b.starts_with(b"FILE") { 0x30 } else { 0x28 };
                protect(&mut b, off);
                all_parsers(&b);
            }
        }
    }

    #[test]
    fn mutated_volume_never_panics() {
        let base = synth_volume(false);
        let fbase = synth_volume(true);
        let mut rng = Rng(0x0bad_cafe_1234_5679);
        for it in 0..1500u32 {
            let mut img = if it % 3 == 0 { fbase.clone() } else { base.clone() };
            for _ in 0..1 + rng.below(10) {
                // hit the metadata areas: boot, MFT, index allocation, second MFT fragment
                let (region, size) = [
                    (0usize, 512usize),
                    (4 * 1024, 32 * 1024),
                    (4 * 1024, 32 * 1024),
                    (50 * 1024, 8192),
                    (80 * 1024, 4096),
                    (100 * 1024, 16 * 1024),
                ][rng.below(6) as usize];
                let off = region + rng.below(size as u64) as usize;
                let n = (1 + rng.below(24) as usize).min(img.len() - off);
                for k in 0..n {
                    img[off + k] = match rng.below(4) {
                        0 => 0,
                        1 => 0xff,
                        _ => rng.next() as u8,
                    };
                }
            }
            if let Ok(mut v) = Volume::open(Box::new(MemVolume(img))) {
                let _ = v.walk();
                let _ = v.list_dir(5);
                let _ = v.list_dir(17);
                let _ = v.resolve("/Windows/System32/ntoskrnl.exe");
                for n in [0u64, 5, 18, 19, 20, 21, 25] {
                    let _ = v.read_data(n, "");
                    let _ = v.attrs_of(n);
                }
                let _ = v.mft_byte_ranges();
            }
        }
    }
}
