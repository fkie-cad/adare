//! Update Sequence Array fixup for multi-sector records (FILE, INDX). NTFS always uses 512-byte
//! strides regardless of the device sector size. The last two bytes of every stride on disk hold
//! the USN; the original bytes live in the USA. A stride whose tail != USN means the record was
//! only partially written (torn write) -> `Error::Fixup`.

use super::{le16, Error, Result};

const STRIDE: usize = 512;

/// Validate the USA and restore the original sector tails in place. `buf` is one whole record
/// (its first 8 bytes are `magic, usa_offset, usa_count`). On error `buf` may be partially restored.
pub fn apply_fixup(buf: &mut [u8]) -> Result<()> {
    if buf.len() < 8 {
        return Err(Error::Corrupt("record too short for USA"));
    }
    let off = le16(buf, 4) as usize;
    let count = le16(buf, 6) as usize;
    if count == 0 {
        return Err(Error::Fixup("usa count is zero"));
    }
    let n = count - 1; // number of protected strides
    if off < 8 || off + count * 2 > buf.len() || n * STRIDE > buf.len() {
        return Err(Error::Fixup("usa outside record"));
    }
    let usn = [buf[off], buf[off + 1]];
    for i in 0..n {
        let tail = (i + 1) * STRIDE - 2;
        if buf[tail..tail + 2] != usn {
            return Err(Error::Fixup("sector tail != update sequence number"));
        }
        let (a, b) = (buf[off + 2 + i * 2], buf[off + 3 + i * 2]);
        buf[tail] = a;
        buf[tail + 1] = b;
    }
    Ok(())
}

/// Copy `raw`, fix the copy up, return it.
pub fn fixup_copy(raw: &[u8]) -> Result<Vec<u8>> {
    let mut v = raw.to_vec();
    apply_fixup(&mut v)?;
    Ok(v)
}

#[cfg(test)]
mod tests {
    use super::super::testutil::protect;
    use super::*;

    fn rec(len: usize) -> Vec<u8> {
        let mut b = vec![0u8; len];
        b[..4].copy_from_slice(b"FILE");
        b[4..6].copy_from_slice(&0x30u16.to_le_bytes());
        b[6..8].copy_from_slice(&((len / 512 + 1) as u16).to_le_bytes());
        for (i, x) in b.iter_mut().enumerate().skip(0x40) {
            *x = (i % 253) as u8;
        }
        b
    }

    #[test]
    fn roundtrip() {
        let orig = rec(1024);
        let mut p = orig.clone();
        protect(&mut p, 0x30);
        assert_ne!(p[510..512], orig[510..512]);
        let f = fixup_copy(&p).unwrap();
        assert_eq!(f[510..512], orig[510..512]);
        assert_eq!(f[1022..1024], orig[1022..1024]);
    }

    #[test]
    fn torn_write_detected() {
        let mut p = rec(1024);
        protect(&mut p, 0x30);
        p[1022] ^= 0xff; // second sector never got the new tail
        assert!(matches!(fixup_copy(&p), Err(Error::Fixup(_))));
        let mut p = rec(4096);
        protect(&mut p, 0x30);
        p[512 * 5 - 1] = 0x77;
        assert!(matches!(fixup_copy(&p), Err(Error::Fixup(_))));
    }

    #[test]
    fn malformed_usa() {
        let mut p = rec(1024);
        p[6] = 0;
        p[7] = 0;
        assert!(apply_fixup(&mut p).is_err());
        let mut p = rec(1024);
        p[6..8].copy_from_slice(&200u16.to_le_bytes()); // covers more than the buffer
        assert!(apply_fixup(&mut p).is_err());
        let mut p = rec(1024);
        p[4..6].copy_from_slice(&0xfff0u16.to_le_bytes());
        assert!(apply_fixup(&mut p).is_err());
        let mut p = rec(1024);
        p[4..6].copy_from_slice(&2u16.to_le_bytes()); // overlaps the header
        assert!(apply_fixup(&mut p).is_err());
        assert!(apply_fixup(&mut [0u8; 4]).is_err());
        assert!(apply_fixup(&mut []).is_err());
    }
}
