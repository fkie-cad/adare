//! Directory indexes: $INDEX_ROOT values and INDX blocks ($I30 = $FILE_NAME keys).

use super::attr::{parse_file_name, FileName, T_FILE_NAME};
use super::fixup::apply_fixup;
use super::{le16, le32, le64, mref_at, Error, MftRef, Result};

pub const IE_SUBNODE: u8 = 0x1;
pub const IE_LAST: u8 = 0x2;
pub const NODE_HAS_CHILDREN: u32 = 0x1;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IndexEntry {
    pub file: MftRef,
    /// `Some` for a $FILE_NAME-keyed entry; `None` for the terminating LAST entry.
    pub name: Option<FileName>,
    /// VCN (in the $INDEX_ALLOCATION) of the child node, if the entry has one.
    pub subnode: Option<u64>,
    pub flags: u8,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IndexRootInfo {
    pub attr_type: u32,
    pub collation: u32,
    pub block_size: u32,
    pub clusters_per_block: u8,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IndexNode {
    /// VCN of this INDX block (None for the root node).
    pub vcn: Option<u64>,
    pub has_children: bool,
    pub index_len: u32,
    pub alloc_size: u32,
    pub entries: Vec<IndexEntry>,
    pub root: Option<IndexRootInfo>,
}

/// Parse the node header at `buf[nh..]` and its entries. `names`: entries carry $FILE_NAME keys.
fn parse_node(buf: &[u8], nh: usize, names: bool) -> Result<(u32, u32, u32, Vec<IndexEntry>)> {
    if nh + 0x10 > buf.len() {
        return Err(Error::Corrupt("index node header outside buffer"));
    }
    let eo = le32(buf, nh) as usize;
    let il = le32(buf, nh + 4) as usize;
    let al = le32(buf, nh + 8);
    let flags = le32(buf, nh + 12);
    if eo < 0x10 || il < eo {
        return Err(Error::Corrupt("index node offsets"));
    }
    let end = nh
        .checked_add(il)
        .filter(|&e| e <= buf.len())
        .ok_or(Error::Corrupt("index length outside buffer"))?;
    let mut off = nh + eo;
    let mut out = Vec::new();
    loop {
        if off + 0x10 > end {
            return Err(Error::Corrupt("index entries not terminated"));
        }
        let elen = le16(buf, off + 8) as usize;
        let klen = le16(buf, off + 10) as usize;
        let eflags = buf[off + 12];
        if elen < 0x10 || elen > end - off {
            return Err(Error::Corrupt("index entry length"));
        }
        let last = eflags & IE_LAST != 0;
        let subnode = if eflags & IE_SUBNODE != 0 {
            if elen < 0x18 {
                return Err(Error::Corrupt("index subnode entry too short"));
            }
            Some(le64(buf, off + elen - 8))
        } else {
            None
        };
        let name = if !last && klen > 0 && names {
            if 0x10 + klen > elen {
                return Err(Error::Corrupt("index key overruns entry"));
            }
            Some(parse_file_name(&buf[off + 0x10..off + 0x10 + klen])?)
        } else {
            None
        };
        out.push(IndexEntry {
            file: mref_at(buf, off),
            name,
            subnode,
            flags: eflags,
        });
        if last {
            break;
        }
        off += elen;
    }
    Ok((il as u32, al, flags, out))
}

/// Parse an INDX block (raw, not fixed up; the fixup is applied to a private copy). `Error::Fixup`
/// signals a torn write. Keys are decoded as $FILE_NAME.
pub fn parse_indx_block(raw: &[u8]) -> Result<IndexNode> {
    parse_indx_block_with(raw, true)
}

/// As `parse_indx_block`; `names = false` for non-$I30 indexes (keys left undecoded).
pub fn parse_indx_block_with(raw: &[u8], names: bool) -> Result<IndexNode> {
    if raw.len() < 0x40 {
        return Err(Error::Corrupt("INDX block too short"));
    }
    if &raw[..4] != b"INDX" {
        return Err(Error::BadMagic("INDX"));
    }
    let mut b = raw.to_vec();
    apply_fixup(&mut b)?;
    let (il, al, flags, entries) = parse_node(&b, 0x18, names)?;
    Ok(IndexNode {
        vcn: Some(le64(&b, 0x10)),
        has_children: flags & NODE_HAS_CHILDREN != 0,
        index_len: il,
        alloc_size: al,
        entries,
        root: None,
    })
}

/// Parse the value of an $INDEX_ROOT attribute (header + root node).
pub fn parse_index_root(value: &[u8]) -> Result<IndexNode> {
    if value.len() < 0x20 {
        return Err(Error::Corrupt("$INDEX_ROOT too short"));
    }
    let root = IndexRootInfo {
        attr_type: le32(value, 0),
        collation: le32(value, 4),
        block_size: le32(value, 8),
        clusters_per_block: value[0xC],
    };
    let (il, al, flags, entries) = parse_node(value, 0x10, root.attr_type == T_FILE_NAME)?;
    Ok(IndexNode {
        vcn: None,
        has_children: flags & NODE_HAS_CHILDREN != 0,
        index_len: il,
        alloc_size: al,
        entries,
        root: Some(root),
    })
}

#[cfg(test)]
mod tests {
    use super::super::testutil::*;
    use super::*;

    fn fe(rec: u64, name: &str, ns: u8) -> Vec<u8> {
        index_entry(mref(rec, 1), Some(fname_value(mref(5, 5), name, ns, 0, 0, 0)), 0, None)
    }
    fn last(sub: Option<u64>) -> Vec<u8> {
        index_entry(0, None, IE_LAST | if sub.is_some() { IE_SUBNODE } else { 0 }, sub)
    }

    #[test]
    fn indx_block_with_subnode() {
        let blk = indx_block(
            3,
            &[
                fe(20, "alpha.txt", 1),
                index_entry(
                    mref(21, 2),
                    Some(fname_value(mref(5, 5), "beta", 3, 0, 0, 0)),
                    IE_SUBNODE,
                    Some(7),
                ),
                last(Some(9)),
            ],
            4096,
            true,
        );
        let n = parse_indx_block(&blk).unwrap();
        assert_eq!(n.vcn, Some(3));
        assert!(n.has_children);
        assert_eq!(n.entries.len(), 3);
        assert_eq!(n.entries[0].file.record, 20);
        assert_eq!(n.entries[0].name.as_ref().unwrap().name, "alpha.txt");
        assert_eq!(n.entries[0].subnode, None);
        assert_eq!(
            (n.entries[1].file, n.entries[1].subnode),
            (MftRef { record: 21, seq: 2 }, Some(7))
        );
        assert_eq!(n.entries[1].name.as_ref().unwrap().namespace, 3);
        assert_eq!(n.entries[2].name, None);
        assert_eq!(n.entries[2].subnode, Some(9));
        assert_eq!(n.entries[2].flags & IE_LAST, IE_LAST);
    }

    #[test]
    fn indx_torn_and_bad() {
        let blk = indx_block(0, &[fe(20, "a", 1), last(None)], 4096, false);
        assert!(parse_indx_block(&blk).is_ok());
        let mut t = blk.clone();
        t[4096 - 2] ^= 1;
        assert!(matches!(parse_indx_block(&t), Err(Error::Fixup(_))));
        let mut t = blk.clone();
        t[..4].copy_from_slice(b"FILE");
        assert!(matches!(parse_indx_block(&t), Err(Error::BadMagic(_))));
        assert!(parse_indx_block(&[0u8; 4096]).is_err());
        assert!(parse_indx_block(&blk[..30]).is_err());
        // index_length beyond the block
        let mut t = blk.clone();
        t[0x1c..0x20].copy_from_slice(&0x10000u32.to_le_bytes());
        assert!(parse_indx_block(&t).is_err());
        // unterminated: strip the LAST flag
        let mut t = indx_block(0, &[fe(20, "a", 1), last(None)], 4096, false);
        let lo = 0x18 + 0x28 + fe(20, "a", 1).len() + 0xC;
        t[lo] &= !IE_LAST;
        assert!(parse_indx_block(&t).is_err());
        // zero-length entry must not loop
        let mut t = blk.clone();
        t[0x40 + 8] = 0;
        t[0x40 + 9] = 0;
        assert!(parse_indx_block(&t).is_err());
    }

    #[test]
    fn index_root() {
        let v = index_root_value(&[fe(30, "x.bin", 1), last(Some(0))], true);
        let n = parse_index_root(&v).unwrap();
        let r = n.root.as_ref().unwrap();
        assert_eq!((r.attr_type, r.collation, r.block_size), (0x30, 1, 4096));
        assert!(n.has_children);
        assert_eq!(n.entries.len(), 2);
        assert_eq!(n.entries[0].name.as_ref().unwrap().name, "x.bin");
        assert_eq!(n.entries[1].subnode, Some(0));
        // non-filename index: keys are left alone
        let mut v2 = index_root_value(&[index_entry(mref(1, 1), Some(vec![9; 8]), 0, None), last(None)], false);
        v2[0..4].copy_from_slice(&0u32.to_le_bytes());
        let n = parse_index_root(&v2).unwrap();
        assert!(n.entries[0].name.is_none());
        // truncations
        assert!(parse_index_root(&v[..0x10]).is_err());
        assert!(parse_index_root(&v[..v.len() - 8]).is_err());
        // key length lying about its size
        let mut v3 = v.clone();
        v3[0x20 + 10] = 0xff;
        assert!(parse_index_root(&v3).is_err());
    }
}
