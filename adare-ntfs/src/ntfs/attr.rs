//! MFT attribute headers and the typed attribute decoders.

use super::runlist::{decode_runlist, Run, MAX_CLUSTERS};
use super::{le16, le32, le64, mref_at, utf16_lossy, Error, MftRef, Result};
use std::collections::HashMap;

pub const T_STANDARD_INFORMATION: u32 = 0x10;
pub const T_ATTRIBUTE_LIST: u32 = 0x20;
pub const T_FILE_NAME: u32 = 0x30;
pub const T_DATA: u32 = 0x80;
pub const T_INDEX_ROOT: u32 = 0x90;
pub const T_INDEX_ALLOCATION: u32 = 0xA0;
pub const T_BITMAP: u32 = 0xB0;
pub const T_REPARSE_POINT: u32 = 0xC0;
pub const ATTR_END: u32 = 0xFFFF_FFFF;

// attribute header flags
pub const AF_COMPRESSED: u16 = 0x0001;
pub const AF_ENCRYPTED: u16 = 0x4000;
pub const AF_SPARSE: u16 = 0x8000;

// $STANDARD_INFORMATION / $FILE_NAME file attribute flags
pub const FA_READONLY: u32 = 0x1;
pub const FA_HIDDEN: u32 = 0x2;
pub const FA_SYSTEM: u32 = 0x4;
pub const FA_SPARSE: u32 = 0x200;
pub const FA_REPARSE: u32 = 0x400;
pub const FA_COMPRESSED: u32 = 0x800;
pub const FA_ENCRYPTED: u32 = 0x4000;

// $FILE_NAME namespaces
pub const NS_POSIX: u8 = 0;
pub const NS_WIN32: u8 = 1;
pub const NS_DOS: u8 = 2;
pub const NS_WIN32_AND_DOS: u8 = 3;

// reparse tags
pub const TAG_WOF: u32 = 0x8000_0017;
pub const TAG_DEDUP: u32 = 0x8000_0013;
pub const TAG_SYMLINK: u32 = 0xA000_000C;
pub const TAG_MOUNT_POINT: u32 = 0xA000_0003;
/// OneDrive / cloud-files placeholders: IO_REPARSE_TAG_CLOUD (0x9000001A) and CLOUD_1..CLOUD_F (0x9000X01A).
pub fn is_cloud_tag(tag: u32) -> bool {
    tag & 0xFFFF_0FFF == 0x9000_001A
}
/// $STANDARD_INFORMATION attributes that say the content is not local (offline, recall on open / on data access).
pub const FA_NOT_LOCAL: u32 = 0x1000 | 0x4_0000 | 0x40_0000;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Attr {
    pub type_code: u32,
    pub id: u16,
    /// Attribute name: stream name for $DATA ("" = unnamed), "$I30" for directory indexes.
    pub name: String,
    pub flags: u16,
    pub body: AttrBody,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AttrBody {
    Resident {
        value: Vec<u8>,
        indexed: u8,
    },
    NonResident {
        start_vcn: u64,
        last_vcn: u64,
        /// Raw mapping pairs of this fragment (decode with `decode_runlist(.., start_vcn)`).
        runlist: Vec<u8>,
        alloc: u64,
        size: u64,
        init: u64,
        compression_unit: u16,
        compressed_size: Option<u64>,
    },
}

impl Attr {
    pub fn is_resident(&self) -> bool {
        matches!(self.body, AttrBody::Resident { .. })
    }
    pub fn resident_value(&self) -> Option<&[u8]> {
        match &self.body {
            AttrBody::Resident { value, .. } => Some(value),
            _ => None,
        }
    }
    pub fn is_unnamed_data(&self) -> bool {
        self.type_code == T_DATA && self.name.is_empty()
    }
}

/// Iterate the attribute headers in `buf[start..end]` (a fixed-up FILE record). Stops at the
/// 0xFFFFFFFF end marker (or silently at the end of the range). Every attribute must lie wholly
/// inside the range.
pub fn parse_attrs(buf: &[u8], start: usize, end: usize) -> Result<Vec<Attr>> {
    let end = end.min(buf.len());
    let mut out = Vec::new();
    let mut off = start;
    loop {
        if off.checked_add(4).is_none_or(|e| e > end) {
            break;
        }
        let ty = le32(buf, off);
        if ty == ATTR_END {
            break;
        }
        if ty == 0 || off + 0x10 > end {
            return Err(Error::Corrupt("attribute header"));
        }
        let len = le32(buf, off + 4) as usize;
        if len < 0x18 || len > end - off {
            return Err(Error::Corrupt("attribute length"));
        }
        out.push(parse_one(&buf[off..off + len], ty)?);
        off += len;
    }
    Ok(out)
}

fn parse_one(a: &[u8], ty: u32) -> Result<Attr> {
    let len = a.len();
    let nonres = a[8] != 0;
    let name_len = a[9] as usize;
    let name_off = le16(a, 0xA) as usize;
    let flags = le16(a, 0xC);
    let id = le16(a, 0xE);
    let name = if name_len > 0 {
        if name_off < 0x10 || name_off + 2 * name_len > len {
            return Err(Error::Corrupt("attribute name"));
        }
        utf16_lossy(&a[name_off..name_off + 2 * name_len])
    } else {
        String::new()
    };
    let body = if !nonres {
        let vlen = le32(a, 0x10) as usize;
        let voff = le16(a, 0x14) as usize;
        if voff < 0x18 || voff.checked_add(vlen).is_none_or(|e| e > len) {
            return Err(Error::Corrupt("resident value out of attribute"));
        }
        AttrBody::Resident {
            value: a[voff..voff + vlen].to_vec(),
            indexed: a[0x16],
        }
    } else {
        if len < 0x40 {
            return Err(Error::Corrupt("non-resident header"));
        }
        let rl_off = le16(a, 0x20) as usize;
        if rl_off < 0x40 || rl_off > len {
            return Err(Error::Corrupt("runlist offset"));
        }
        let cu = le16(a, 0x22);
        AttrBody::NonResident {
            start_vcn: le64(a, 0x10),
            last_vcn: le64(a, 0x18),
            runlist: a[rl_off..].to_vec(),
            alloc: le64(a, 0x28),
            size: le64(a, 0x30),
            init: le64(a, 0x38),
            compression_unit: cu,
            compressed_size: (len >= 0x48 && (flags & AF_COMPRESSED != 0 || cu != 0)).then(|| le64(a, 0x40)),
        }
    };
    Ok(Attr {
        type_code: ty,
        id,
        name,
        flags,
        body,
    })
}

// ------------------------------------------------------------------ typed decoders

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StandardInfo {
    /// Raw FILETIME values (100 ns ticks since 1601-01-01 UTC).
    pub created: u64,
    pub modified: u64,
    pub mft_modified: u64,
    pub accessed: u64,
    pub attrs: u32,
    pub security_id: Option<u32>,
    pub usn: Option<u64>,
}

pub fn parse_standard_information(v: &[u8]) -> Result<StandardInfo> {
    if v.len() < 0x24 {
        return Err(Error::Corrupt("$STANDARD_INFORMATION too short"));
    }
    let long = v.len() >= 0x48;
    Ok(StandardInfo {
        created: le64(v, 0),
        modified: le64(v, 8),
        mft_modified: le64(v, 0x10),
        accessed: le64(v, 0x18),
        attrs: le32(v, 0x20),
        security_id: long.then(|| le32(v, 0x34)),
        usn: long.then(|| le64(v, 0x40)),
    })
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FileName {
    pub parent: MftRef,
    pub created: u64,
    pub modified: u64,
    pub mft_modified: u64,
    pub accessed: u64,
    pub alloc_size: u64,
    pub real_size: u64,
    pub flags: u32,
    pub reparse_or_ea: u32,
    pub namespace: u8,
    pub name: String,
}

pub fn parse_file_name(v: &[u8]) -> Result<FileName> {
    if v.len() < 0x42 {
        return Err(Error::Corrupt("$FILE_NAME too short"));
    }
    let n = v[0x40] as usize;
    if 0x42 + 2 * n > v.len() {
        return Err(Error::Corrupt("$FILE_NAME name overruns value"));
    }
    Ok(FileName {
        parent: mref_at(v, 0),
        created: le64(v, 8),
        modified: le64(v, 0x10),
        mft_modified: le64(v, 0x18),
        accessed: le64(v, 0x20),
        alloc_size: le64(v, 0x28),
        real_size: le64(v, 0x30),
        flags: le32(v, 0x38),
        reparse_or_ea: le32(v, 0x3C),
        namespace: v[0x41],
        name: utf16_lossy(&v[0x42..0x42 + 2 * n]),
    })
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AttrListEntry {
    pub type_code: u32,
    pub name: String,
    pub start_vcn: u64,
    pub file: MftRef,
    pub id: u16,
}

pub fn parse_attribute_list(v: &[u8]) -> Result<Vec<AttrListEntry>> {
    let mut out = Vec::new();
    let mut off = 0usize;
    while off + 0x1A <= v.len() {
        let ty = le32(v, off);
        if ty == 0 {
            break; // zero padding
        }
        let rl = le16(v, off + 4) as usize;
        if rl < 0x1A || rl > v.len() - off {
            return Err(Error::Corrupt("attribute list entry length"));
        }
        let nl = v[off + 6] as usize;
        let no = v[off + 7] as usize;
        let name = if nl > 0 {
            if no < 0x1A || no + 2 * nl > rl {
                return Err(Error::Corrupt("attribute list entry name"));
            }
            utf16_lossy(&v[off + no..off + no + 2 * nl])
        } else {
            String::new()
        };
        out.push(AttrListEntry {
            type_code: ty,
            name,
            start_vcn: le64(v, off + 8),
            file: mref_at(v, off + 0x10),
            id: le16(v, off + 0x18),
        });
        off += rl;
    }
    Ok(out)
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ReparseInfo {
    pub tag: u32,
    pub data_len: u16,
}

pub fn parse_reparse(v: &[u8]) -> Result<ReparseInfo> {
    if v.len() < 8 {
        return Err(Error::Corrupt("$REPARSE_POINT too short"));
    }
    Ok(ReparseInfo {
        tag: le32(v, 0),
        data_len: le16(v, 4),
    })
}

// ------------------------------------------------------- merged (cross-record) attributes

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NonRes {
    pub runs: Vec<Run>,
    pub alloc: u64,
    pub size: u64,
    pub init: u64,
    pub compression_unit: u16,
    pub compressed_size: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AttrData {
    Resident(Vec<u8>),
    NonResident(NonRes),
}

/// An attribute of a whole file: resident value, or all fragments of a non-resident attribute
/// (same type + name, from the base and extension records) merged into one runlist.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FileAttr {
    pub type_code: u32,
    pub name: String,
    pub flags: u16,
    pub id: u16,
    pub data: AttrData,
}

impl FileAttr {
    /// Data size (resident value length / non-resident real size).
    pub fn size(&self) -> u64 {
        match &self.data {
            AttrData::Resident(v) => v.len() as u64,
            AttrData::NonResident(n) => n.size,
        }
    }
    pub fn resident(&self) -> Option<&[u8]> {
        match &self.data {
            AttrData::Resident(v) => Some(v),
            _ => None,
        }
    }
}

struct Frag {
    start_vcn: u64,
    runlist: Vec<u8>,
    alloc: u64,
    size: u64,
    init: u64,
    cu: u16,
    csize: Option<u64>,
    flags: u16,
    id: u16,
}

/// Merge raw attributes (base record first, then extension records) into per-file attributes.
/// Non-resident fragments of the same (type, name) are sorted by start VCN; the first (VCN 0)
/// fragment supplies the sizes and flags. Gaps between fragments stay unmapped.
pub fn merge_attrs(attrs: Vec<Attr>) -> Result<Vec<FileAttr>> {
    let mut out: Vec<FileAttr> = Vec::new();
    let mut idx: HashMap<(u32, String), usize> = HashMap::new();
    let mut frags: HashMap<usize, Vec<Frag>> = HashMap::new();
    for a in attrs {
        match a.body {
            AttrBody::Resident { value, .. } => out.push(FileAttr {
                type_code: a.type_code,
                name: a.name,
                flags: a.flags,
                id: a.id,
                data: AttrData::Resident(value),
            }),
            AttrBody::NonResident {
                start_vcn,
                runlist,
                alloc,
                size,
                init,
                compression_unit,
                compressed_size,
                ..
            } => {
                let key = (a.type_code, a.name.clone());
                let i = *idx.entry(key).or_insert_with(|| {
                    out.push(FileAttr {
                        type_code: a.type_code,
                        name: a.name.clone(),
                        flags: a.flags,
                        id: a.id,
                        data: AttrData::NonResident(NonRes {
                            runs: vec![],
                            alloc: 0,
                            size: 0,
                            init: 0,
                            compression_unit: 0,
                            compressed_size: None,
                        }),
                    });
                    out.len() - 1
                });
                frags.entry(i).or_default().push(Frag {
                    start_vcn,
                    runlist,
                    alloc,
                    size,
                    init,
                    cu: compression_unit,
                    csize: compressed_size,
                    flags: a.flags,
                    id: a.id,
                });
            }
        }
    }
    for (i, mut fr) in frags {
        fr.sort_by_key(|f| f.start_vcn);
        if fr[0].start_vcn != 0 {
            return Err(Error::Corrupt("non-resident attribute: first fragment (VCN 0) missing"));
        }
        let mut runs: Vec<Run> = Vec::new();
        let mut end = 0u64;
        for f in &fr {
            if f.start_vcn < end {
                return Err(Error::Corrupt("non-resident attribute: overlapping fragments"));
            }
            let r = decode_runlist(&f.runlist, f.start_vcn)?;
            if let Some(l) = r.last() {
                end = l.vcn + l.len;
                if end > MAX_CLUSTERS {
                    return Err(Error::Corrupt("non-resident attribute: too many clusters"));
                }
            }
            runs.extend(r);
        }
        let f0 = &fr[0];
        out[i].flags = f0.flags;
        out[i].id = f0.id;
        out[i].data = AttrData::NonResident(NonRes {
            runs,
            alloc: f0.alloc,
            size: f0.size,
            init: f0.init,
            compression_unit: f0.cu,
            compressed_size: f0.csize,
        });
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::super::testutil::*;
    use super::*;

    fn area(attrs: &[Vec<u8>]) -> Vec<u8> {
        let mut b: Vec<u8> = attrs.concat();
        b.extend_from_slice(&[0xff; 4]);
        b.extend_from_slice(&[0; 4]);
        b
    }

    #[test]
    fn iterate_resident_nonresident_named() {
        let a1 = res_attr(T_DATA, "", 1, b"hello");
        let a2 = res_attr(T_DATA, "zone", 2, b"xx");
        let rl = encode_runs(&[(Some(0x100), 4), (None, 2)]);
        let a3 = nonres_attr(T_DATA, "big", 3, AF_SPARSE, 0, 5, &rl, 6 * 1024, 5000, 4000);
        let a4 = nonres_attr(T_DATA, "", 4, AF_COMPRESSED, 0, 3, &rl, 4096, 100, 100);
        let buf = area(&[a1, a2, a3, a4]);
        let v = parse_attrs(&buf, 0, buf.len()).unwrap();
        assert_eq!(v.len(), 4);
        assert!(v[0].is_unnamed_data() && v[0].resident_value() == Some(&b"hello"[..]));
        assert_eq!((v[1].name.as_str(), v[1].id), ("zone", 2));
        match &v[2].body {
            AttrBody::NonResident {
                start_vcn,
                last_vcn,
                alloc,
                size,
                init,
                runlist,
                compressed_size,
                ..
            } => {
                assert_eq!((*start_vcn, *last_vcn, *alloc, *size, *init), (0, 5, 6144, 5000, 4000));
                assert_eq!(decode_runlist(runlist, 0).unwrap().len(), 2);
                assert_eq!(*compressed_size, None);
            }
            _ => panic!(),
        }
        assert_eq!(v[2].flags, AF_SPARSE);
        assert!(matches!(
            v[3].body,
            AttrBody::NonResident {
                compressed_size: Some(_),
                ..
            }
        ));
        // start offset skips earlier attributes; missing end marker is tolerated
        let off = res_attr(T_DATA, "", 1, b"hello").len();
        let w = parse_attrs(&buf, off, buf.len()).unwrap();
        assert_eq!(w.len(), 3);
        let nomark = [res_attr(T_DATA, "", 1, b"q")].concat();
        assert_eq!(parse_attrs(&nomark, 0, nomark.len()).unwrap().len(), 1);
    }

    #[test]
    fn rejects_overrun_attributes() {
        let mut a = res_attr(T_DATA, "", 1, b"hello");
        let n = a.len();
        a[4..8].copy_from_slice(&((n + 8) as u32).to_le_bytes());
        assert!(parse_attrs(&area(&[a.clone()]), 0, n).is_err());
        a[4..8].copy_from_slice(&8u32.to_le_bytes()); // too small for a header: would loop forever if accepted
        assert!(parse_attrs(&area(&[a.clone()]), 0, n + 8).is_err());
        a[4..8].copy_from_slice(&(n as u32).to_le_bytes());
        a[0x10..0x14].copy_from_slice(&0x1000u32.to_le_bytes()); // value past attribute
        assert!(parse_attrs(&area(&[a.clone()]), 0, n + 8).is_err());
        let mut b = res_attr(T_DATA, "nm", 1, b"hello");
        b[9] = 100; // name longer than attribute
        assert!(parse_attrs(&area(&[b]), 0, n + 16).is_err());
        let rl = encode_runs(&[(Some(1), 1)]);
        let mut c = nonres_attr(T_DATA, "", 1, 0, 0, 0, &rl, 1024, 1024, 1024);
        c[0x20..0x22].copy_from_slice(&0x7000u16.to_le_bytes());
        assert!(parse_attrs(&area(&[c]), 0, 0x60).is_err());
        assert!(parse_attrs(&[1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0], 0, 16).is_err());
        // type 0 is never valid
        assert!(parse_attrs(&[0u8; 32], 0, 32).is_err());
    }

    #[test]
    fn file_name_utf16() {
        let v = fname_value(mref(5, 5), "Ünï-文件.txt", NS_WIN32, 0x20, 4096, 17);
        let f = parse_file_name(&v).unwrap();
        assert_eq!(f.name, "Ünï-文件.txt");
        assert_eq!(f.parent, MftRef { record: 5, seq: 5 });
        assert_eq!((f.namespace, f.flags, f.alloc_size, f.real_size), (1, 0x20, 4096, 17));
        // lone surrogate -> replacement char, not an error
        let mut v = fname_value(mref(5, 5), "ab", 0, 0, 0, 0);
        v[0x42..0x44].copy_from_slice(&0xD800u16.to_le_bytes());
        assert_eq!(parse_file_name(&v).unwrap().name, "\u{FFFD}b");
        // declared length overruns
        let mut v = fname_value(mref(5, 5), "ab", 0, 0, 0, 0);
        v[0x40] = 200;
        assert!(parse_file_name(&v).is_err());
        assert!(parse_file_name(&v[..0x41]).is_err());
    }

    #[test]
    fn standard_info_and_reparse() {
        let v = si_value(FA_HIDDEN | FA_SPARSE);
        let s = parse_standard_information(&v).unwrap();
        assert_eq!(s.attrs, 0x202);
        assert_eq!(
            (s.created, s.modified, s.mft_modified, s.accessed),
            (111, 222, 333, 444)
        );
        assert_eq!(s.usn, Some(0));
        assert!(parse_standard_information(&v[..0x20]).is_err());
        assert_eq!(parse_standard_information(&v[..0x30]).unwrap().usn, None);
        let r = reparse_value(TAG_WOF, 4);
        assert_eq!(
            parse_reparse(&r).unwrap(),
            ReparseInfo {
                tag: 0x8000_0017,
                data_len: 4
            }
        );
        assert!(parse_reparse(&r[..7]).is_err());
    }

    #[test]
    fn attribute_list() {
        let v = [
            al_entry(T_DATA, "", 0, mref(0, 1), 3),
            al_entry(T_DATA, "ads", 16, mref(15, 1), 4),
        ]
        .concat();
        let l = parse_attribute_list(&v).unwrap();
        assert_eq!(l.len(), 2);
        assert_eq!(
            (
                l[1].type_code,
                l[1].name.as_str(),
                l[1].start_vcn,
                l[1].file.record,
                l[1].id
            ),
            (T_DATA, "ads", 16, 15, 4)
        );
        // zero record length must not loop
        let mut z = v.clone();
        z[4] = 0;
        z[5] = 0;
        assert!(parse_attribute_list(&z).is_err());
        let mut z = v.clone();
        z[4] = 0xff;
        assert!(parse_attribute_list(&z).is_err());
        let mut z = v.clone();
        z[7] = 0xf0; // name offset out of entry
        z[6] = 0x7f;
        assert!(parse_attribute_list(&z).is_err());
        assert!(parse_attribute_list(&[]).unwrap().is_empty());
    }

    #[test]
    fn merge_fragments() {
        let f1 = nonres_attr(T_DATA, "", 1, 0, 0, 3, &encode_runs(&[(Some(50), 4)]), 8192, 7000, 7000);
        let f2 = nonres_attr(T_DATA, "", 1, 0, 4, 7, &encode_runs(&[(Some(900), 4)]), 0, 0, 0);
        let res = res_attr(T_FILE_NAME, "", 2, b"x");
        let parse = |bs: &[Vec<u8>]| parse_attrs(&area(bs), 0, usize::MAX).unwrap();
        // fragment order must not matter
        for order in [[f1.clone(), f2.clone()], [f2.clone(), f1.clone()]] {
            let mut all = parse(&order);
            all.extend(parse(&[res.clone()]));
            let m = merge_attrs(all).unwrap();
            assert_eq!(m.len(), 2);
            let d = m.iter().find(|a| a.type_code == T_DATA).unwrap();
            match &d.data {
                AttrData::NonResident(n) => {
                    assert_eq!(n.size, 7000);
                    assert_eq!(
                        n.runs,
                        vec![
                            Run {
                                vcn: 0,
                                lcn: Some(50),
                                len: 4
                            },
                            Run {
                                vcn: 4,
                                lcn: Some(900),
                                len: 4
                            }
                        ]
                    );
                }
                _ => panic!(),
            }
        }
        // missing first fragment
        assert!(merge_attrs(parse(&[f2.clone()])).is_err());
        // overlapping fragments
        let f3 = nonres_attr(T_DATA, "", 1, 0, 2, 5, &encode_runs(&[(Some(70), 4)]), 0, 0, 0);
        assert!(merge_attrs(parse(&[f1.clone(), f3])).is_err());
        // different name = different attribute
        let g = nonres_attr(T_DATA, "s", 1, 0, 0, 0, &encode_runs(&[(Some(1), 1)]), 1024, 10, 10);
        assert_eq!(merge_attrs(parse(&[f1, g])).unwrap().len(), 2);
    }
}
