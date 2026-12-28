//! NTFS boot sector / BPB.

use super::{le16, le64, Error, Result};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Boot {
    pub bytes_per_sector: u32,
    pub sectors_per_cluster: u32,
    pub cluster_size: u32,
    pub total_sectors: u64,
    pub mft_lcn: u64,
    pub mftmirr_lcn: u64,
    pub mft_record_size: u32,
    pub index_record_size: u32,
    pub serial: u64,
}

/// `clusters_per_*_record` byte: positive = number of clusters, negative = 2^(-v) bytes.
fn record_size(v: u8, cluster_size: u32, what: &'static str) -> Result<u32> {
    let s = v as i8;
    let sz = if s > 0 {
        (s as u32).checked_mul(cluster_size).ok_or(Error::Corrupt(what))?
    } else if s < 0 {
        let sh = -(s as i32);
        if sh > 20 {
            return Err(Error::Corrupt(what));
        }
        1u32 << sh
    } else {
        return Err(Error::Corrupt(what));
    };
    if !sz.is_power_of_two() || !(512..=1 << 20).contains(&sz) {
        return Err(Error::Corrupt(what));
    }
    Ok(sz)
}

pub fn parse_boot(b: &[u8]) -> Result<Boot> {
    if b.len() < 0x50 {
        return Err(Error::Corrupt("boot sector too short"));
    }
    if &b[3..11] != b"NTFS    " {
        return Err(Error::BadMagic("NTFS boot sector OEM id"));
    }
    let bps = le16(b, 11) as u32;
    if !bps.is_power_of_two() || !(512..=4096).contains(&bps) {
        return Err(Error::Corrupt("bytes per sector"));
    }
    let v = b[13];
    let spc: u32 = match v {
        1..=0x80 if v.is_power_of_two() => v as u32,
        0xF4..=0xFF => 1u32 << (256 - v as u32),
        _ => return Err(Error::Corrupt("sectors per cluster")),
    };
    let cluster_size = bps
        .checked_mul(spc)
        .filter(|&c| c <= 64 << 20)
        .ok_or(Error::Corrupt("cluster size"))?;
    let mft_lcn = le64(b, 0x30);
    let mftmirr_lcn = le64(b, 0x38);
    if mft_lcn.checked_mul(cluster_size as u64).is_none() || mftmirr_lcn.checked_mul(cluster_size as u64).is_none() {
        return Err(Error::Corrupt("mft lcn overflow"));
    }
    Ok(Boot {
        bytes_per_sector: bps,
        sectors_per_cluster: spc,
        cluster_size,
        total_sectors: le64(b, 0x28),
        mft_lcn,
        mftmirr_lcn,
        mft_record_size: record_size(b[0x40], cluster_size, "clusters per mft record")?,
        index_record_size: record_size(b[0x44], cluster_size, "clusters per index record")?,
        serial: le64(b, 0x48),
    })
}

#[cfg(test)]
mod tests {
    use super::super::testutil::boot_sector;
    use super::*;

    #[test]
    fn decode_typical() {
        // 512 B sectors, 8 spc (4 KiB clusters), mft record 0xF6 = 1024 B, index 0xF4 = 4096 B.
        let b = boot_sector(512, 8, 1000, 4, 2, 0xF6u8 as i8, 0xF4u8 as i8, 0x1122_3344_5566_7788);
        let p = parse_boot(&b).unwrap();
        assert_eq!(p.cluster_size, 4096);
        assert_eq!(p.mft_record_size, 1024);
        assert_eq!(p.index_record_size, 4096);
        assert_eq!(
            (p.mft_lcn, p.mftmirr_lcn, p.total_sectors, p.serial),
            (4, 2, 1000, 0x1122_3344_5566_7788)
        );
    }

    #[test]
    fn positive_clusters_per_record() {
        // 1 cluster of 4096 per MFT record (also seen on 4Kn drives), 1 cluster per index record
        let b = boot_sector(4096, 1, 10, 1, 1, 1, 1, 0);
        let p = parse_boot(&b).unwrap();
        assert_eq!(
            (p.cluster_size, p.mft_record_size, p.index_record_size),
            (4096, 4096, 4096)
        );
    }

    #[test]
    fn cluster_size_encodings() {
        for (v, spc) in [
            (1u8, 1u32),
            (2, 2),
            (8, 8),
            (0x80, 128),
            (0xFF, 2),
            (0xFE, 4),
            (0xF8, 256),
            (0xF4, 4096),
        ] {
            let mut b = boot_sector(512, 1, 10, 1, 1, 0xF6u8 as i8, 0xF4u8 as i8, 0);
            b[13] = v;
            let p = parse_boot(&b).unwrap();
            assert_eq!(p.sectors_per_cluster, spc, "v={v:#x}");
            assert_eq!(p.cluster_size, spc * 512);
        }
        for bad in [0u8, 3, 0x81, 0xF0, 0xF3] {
            let mut b = boot_sector(512, 1, 10, 1, 1, 0xF6u8 as i8, 0xF4u8 as i8, 0);
            b[13] = bad;
            assert!(parse_boot(&b).is_err(), "v={bad:#x}");
        }
    }

    #[test]
    fn rejects_bad() {
        let good = boot_sector(512, 2, 10, 4, 2, 0xF6u8 as i8, 0xF4u8 as i8, 0);
        let mut b = good.clone();
        b[3] = b'X';
        assert!(matches!(parse_boot(&b), Err(Error::BadMagic(_))));
        let mut b = good.clone();
        b[11] = 0x01; // 1 byte sectors
        b[12] = 0;
        assert!(parse_boot(&b).is_err());
        let mut b = good.clone();
        b[0x40] = 0; // zero
        assert!(parse_boot(&b).is_err());
        let mut b = good.clone();
        b[0x40] = 0xE0; // 2^32 bytes
        assert!(parse_boot(&b).is_err());
        let mut b = good.clone();
        b[0x30..0x38].copy_from_slice(&u64::MAX.to_le_bytes());
        assert!(parse_boot(&b).is_err());
        assert!(parse_boot(&good[..0x40]).is_err());
        assert!(parse_boot(&[]).is_err());
    }
}
