//! FILE (MFT) record header and its attribute list.

use super::attr::{parse_attrs, Attr};
use super::fixup::apply_fixup;
use super::{le16, le32, le64, mref_at, Error, MftRef, Result};

pub const FR_IN_USE: u16 = 0x1;
pub const FR_DIRECTORY: u16 = 0x2;
pub const FR_EXTENSION: u16 = 0x4;
pub const FR_VIEW_INDEX: u16 = 0x8;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Record {
    pub lsn: u64,
    pub seq: u16,
    pub link_count: u16,
    pub flags: u16,
    pub bytes_in_use: u32,
    pub bytes_allocated: u32,
    /// Base record reference (all-zero for a base record).
    pub base: MftRef,
    pub next_attr_id: u16,
    /// Own record number (NTFS 3.1+ headers only).
    pub record_number: Option<u32>,
    pub attrs: Vec<Attr>,
}

impl Record {
    pub fn in_use(&self) -> bool {
        self.flags & FR_IN_USE != 0
    }
    pub fn is_dir(&self) -> bool {
        self.flags & FR_DIRECTORY != 0
    }
    /// True for an extension record (its attributes belong to another base record). The whole 8-byte reference
    /// counts: an extension record of $MFT itself points at record 0 (with its sequence number, so non-zero).
    pub fn is_extension(&self) -> bool {
        self.base.to_raw() != 0
    }
}

/// Parse an already fixed-up FILE record.
pub fn parse_record(buf: &[u8]) -> Result<Record> {
    if buf.len() < 0x30 {
        return Err(Error::Corrupt("FILE record too short"));
    }
    match &buf[..4] {
        b"FILE" => {}
        b"BAAD" => return Err(Error::BadMagic("BAAD (record flagged bad by chkdsk)")),
        _ => return Err(Error::BadMagic("FILE")),
    }
    let first = le16(buf, 0x14) as usize;
    let in_use = le32(buf, 0x18) as usize;
    if first < 0x18 || first > in_use || in_use > buf.len() {
        return Err(Error::Corrupt("FILE record: attribute area outside record"));
    }
    let usa_off = le16(buf, 4) as usize;
    let attrs = parse_attrs(buf, first, in_use)?;
    Ok(Record {
        lsn: le64(buf, 8),
        seq: le16(buf, 0x10),
        link_count: le16(buf, 0x12),
        flags: le16(buf, 0x16),
        bytes_in_use: in_use as u32,
        bytes_allocated: le32(buf, 0x1C),
        base: mref_at(buf, 0x20),
        next_attr_id: le16(buf, 0x28),
        record_number: (usa_off >= 0x30 && first >= 0x30).then(|| le32(buf, 0x2C)),
        attrs,
    })
}

/// Copy `raw`, apply the USA fixup (`Error::Fixup` on a torn write), parse.
pub fn parse_record_raw(raw: &[u8]) -> Result<Record> {
    if raw.len() < 0x30 {
        return Err(Error::Corrupt("FILE record too short"));
    }
    match &raw[..4] {
        b"FILE" => {}
        b"BAAD" => return Err(Error::BadMagic("BAAD (record flagged bad by chkdsk)")),
        _ => return Err(Error::BadMagic("FILE")),
    }
    let mut v = raw.to_vec();
    apply_fixup(&mut v)?;
    parse_record(&v)
}

#[cfg(test)]
mod tests {
    use super::super::attr::*;
    use super::super::testutil::*;
    use super::*;

    fn sample() -> Vec<u8> {
        file_record(
            42,
            7,
            FR_IN_USE,
            0,
            &[
                nonres_attr(T_DATA, "", 1, 0, 0, 0, &encode_runs(&[(Some(5), 1)]), 1024, 700, 700),
                res_attr(
                    T_FILE_NAME,
                    "",
                    2,
                    &fname_value(mref(5, 5), "a.txt", NS_WIN32, 0, 0, 700),
                ),
            ],
            1024,
        )
    }

    #[test]
    fn parse_header_and_attrs() {
        let raw = sample();
        let r = parse_record_raw(&raw).unwrap();
        assert_eq!((r.seq, r.link_count, r.flags, r.record_number), (7, 1, 1, Some(42)));
        assert!(r.in_use() && !r.is_dir() && !r.is_extension());
        assert_eq!(r.base, MftRef::default());
        assert_eq!(r.attrs.len(), 2);
        assert_eq!(r.bytes_allocated, 1024);
        // a record whose raw form was not fixed up is not parseable by the raw entry point once torn
        let mut torn = raw.clone();
        torn[1022] ^= 0x55;
        assert!(matches!(parse_record_raw(&torn), Err(Error::Fixup(_))));
    }

    #[test]
    fn magics() {
        let mut raw = sample();
        raw[..4].copy_from_slice(b"BAAD");
        assert!(matches!(parse_record_raw(&raw), Err(Error::BadMagic(_))));
        assert!(matches!(parse_record_raw(&[0u8; 1024]), Err(Error::BadMagic(_))));
        assert!(matches!(parse_record(&[0u8; 1024]), Err(Error::BadMagic(_))));
        assert!(parse_record_raw(&raw[..20]).is_err());
    }

    #[test]
    fn bad_offsets() {
        let mut b = fixed(&sample());
        b[0x18..0x1c].copy_from_slice(&5000u32.to_le_bytes()); // in-use beyond buffer
        assert!(parse_record(&b).is_err());
        let mut b = fixed(&sample());
        b[0x14..0x16].copy_from_slice(&0x4u16.to_le_bytes()); // first attr inside header
        assert!(parse_record(&b).is_err());
        let mut b = fixed(&sample());
        b[0x14..0x16].copy_from_slice(&0x400u16.to_le_bytes()); // first attr past bytes in use
        assert!(parse_record(&b).is_err());
    }

    fn fixed(raw: &[u8]) -> Vec<u8> {
        super::super::fixup::fixup_copy(raw).unwrap()
    }
}
