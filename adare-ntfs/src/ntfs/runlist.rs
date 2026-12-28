//! Mapping-pairs (runlist) decoding and VCN -> LCN helpers.

use super::{Error, Result};

/// Refuse runlists that map more than 2^40 clusters (hostile / corrupt).
pub const MAX_CLUSTERS: u64 = 1 << 40;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Run {
    pub vcn: u64,
    /// `None` = sparse (hole, reads as zeros).
    pub lcn: Option<u64>,
    pub len: u64,
}

/// Decode a runlist whose first run starts at `start_vcn`. Stops at the 0x00 terminator or the end
/// of `b`. Rejects length size outside 1..=8, offset size > 8, zero-length runs, negative absolute
/// LCNs, overflow and totals above `MAX_CLUSTERS`.
pub fn decode_runlist(b: &[u8], start_vcn: u64) -> Result<Vec<Run>> {
    let mut runs = Vec::new();
    let mut i = 0usize;
    let mut vcn = start_vcn;
    let mut lcn: i64 = 0;
    while i < b.len() && b[i] != 0 {
        let h = b[i];
        let ls = (h & 0x0f) as usize;
        let os = (h >> 4) as usize;
        if !(1..=8).contains(&ls) || os > 8 {
            return Err(Error::Corrupt("runlist: bad size nibbles"));
        }
        i += 1;
        if i + ls + os > b.len() {
            return Err(Error::Corrupt("runlist: truncated run"));
        }
        let mut len = 0u64;
        for k in 0..ls {
            len |= (b[i + k] as u64) << (8 * k);
        }
        i += ls;
        if len == 0 {
            return Err(Error::Corrupt("runlist: zero-length run"));
        }
        if len > MAX_CLUSTERS {
            return Err(Error::Corrupt("runlist: run too long"));
        }
        let run_lcn = if os == 0 {
            None
        } else {
            let mut d = 0u64;
            for k in 0..os {
                d |= (b[i + k] as u64) << (8 * k);
            }
            if b[i + os - 1] & 0x80 != 0 && os < 8 {
                d |= !0u64 << (8 * os); // sign-extend
            }
            i += os;
            lcn = lcn
                .checked_add(d as i64)
                .ok_or(Error::Corrupt("runlist: lcn overflow"))?;
            if lcn < 0 {
                return Err(Error::Corrupt("runlist: negative lcn"));
            }
            if (lcn as u64).checked_add(len).is_none_or(|e| e > MAX_CLUSTERS) {
                return Err(Error::Corrupt("runlist: lcn out of range"));
            }
            Some(lcn as u64)
        };
        let end = vcn
            .checked_add(len)
            .filter(|&e| e <= MAX_CLUSTERS)
            .ok_or(Error::Corrupt("runlist: vcn overflow"))?;
        runs.push(Run { vcn, lcn: run_lcn, len });
        vcn = end;
    }
    Ok(runs)
}

/// Run containing `vcn` and the cluster offset of `vcn` inside it. `runs` must be sorted by vcn.
pub fn find_run(runs: &[Run], vcn: u64) -> Option<(&Run, u64)> {
    let i = runs.partition_point(|r| r.vcn.saturating_add(r.len) <= vcn);
    let r = runs.get(i)?;
    (r.vcn <= vcn).then(|| (r, vcn - r.vcn))
}

/// Physical cluster of `vcn`; `None` if sparse or unmapped.
pub fn vcn_to_lcn(runs: &[Run], vcn: u64) -> Option<u64> {
    let (r, k) = find_run(runs, vcn)?;
    r.lcn.map(|l| l + k)
}

/// Total clusters covered by `runs` (sparse included), saturating.
pub fn total_clusters(runs: &[Run]) -> u64 {
    runs.iter().fold(0u64, |a, r| a.saturating_add(r.len))
}

/// Device byte ranges `(offset, len)` of the non-sparse runs, `vol_off` added, adjacent ranges
/// merged. Runs whose byte range would overflow are skipped.
pub fn runs_to_byte_ranges(runs: &[Run], cluster_size: u64, vol_off: u64) -> Vec<(u64, u64)> {
    let mut out: Vec<(u64, u64)> = Vec::new();
    for r in runs {
        let Some(l) = r.lcn else { continue };
        let (Some(off), Some(len)) = (l.checked_mul(cluster_size), r.len.checked_mul(cluster_size)) else {
            continue;
        };
        let Some(off) = off.checked_add(vol_off) else { continue };
        match out.last_mut() {
            Some(p) if p.0.checked_add(p.1) == Some(off) => p.1 += len,
            _ => out.push((off, len)),
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn simple() {
        // len 0x20 clusters at LCN 0x100
        let r = decode_runlist(&[0x21, 0x20, 0x00, 0x01, 0x00], 0).unwrap();
        assert_eq!(
            r,
            vec![Run {
                vcn: 0,
                lcn: Some(0x100),
                len: 0x20
            }]
        );
        assert_eq!(vcn_to_lcn(&r, 5), Some(0x105));
        assert_eq!(vcn_to_lcn(&r, 0x20), None);
        assert!(decode_runlist(&[], 0).unwrap().is_empty());
        assert!(decode_runlist(&[0], 7).unwrap().is_empty());
    }

    #[test]
    fn multiple_with_negative_delta() {
        // run1: 4 clusters @ 0x1000; run2: 2 clusters @ 0x1000-0x10 = 0xff0 (delta -0x10 = 0xf0 as i8? needs 2 bytes: 0xfff0)
        let b = [0x21, 0x04, 0x00, 0x10, 0x21, 0x02, 0xf0, 0xff, 0x11, 0x01, 0x20, 0x00];
        let r = decode_runlist(&b, 10).unwrap();
        assert_eq!(
            r,
            vec![
                Run {
                    vcn: 10,
                    lcn: Some(0x1000),
                    len: 4
                },
                Run {
                    vcn: 14,
                    lcn: Some(0xff0),
                    len: 2
                },
                Run {
                    vcn: 16,
                    lcn: Some(0x1010),
                    len: 1
                },
            ]
        );
        assert_eq!(vcn_to_lcn(&r, 15), Some(0xff1));
        assert_eq!(vcn_to_lcn(&r, 9), None);
        // 1-byte signed delta: -2
        let r = decode_runlist(&[0x11, 0x01, 0x10, 0x11, 0x01, 0xfe, 0x00], 0).unwrap();
        assert_eq!(r[1].lcn, Some(0x0e));
    }

    #[test]
    fn sparse() {
        let r = decode_runlist(&[0x11, 0x02, 0x30, 0x01, 0x05, 0x11, 0x03, 0x04, 0x00], 0).unwrap();
        assert_eq!(r[0].lcn, Some(0x30));
        assert_eq!(
            r[1],
            Run {
                vcn: 2,
                lcn: None,
                len: 5
            }
        );
        // delta after the sparse run is relative to the last real LCN
        assert_eq!(
            r[2],
            Run {
                vcn: 7,
                lcn: Some(0x34),
                len: 3
            }
        );
        assert_eq!(vcn_to_lcn(&r, 3), None);
        assert_eq!(find_run(&r, 3).map(|(r, k)| (r.vcn, k)), Some((2, 1)));
        let ranges = runs_to_byte_ranges(&r, 4096, 1 << 20);
        assert_eq!(
            ranges,
            vec![((1 << 20) + 0x30 * 4096, 2 * 4096), ((1 << 20) + 0x34 * 4096, 3 * 4096)]
        );
    }

    #[test]
    fn byte_ranges_merge_adjacent() {
        let r = [
            Run {
                vcn: 0,
                lcn: Some(10),
                len: 2,
            },
            Run {
                vcn: 2,
                lcn: Some(12),
                len: 3,
            },
            Run {
                vcn: 5,
                lcn: Some(100),
                len: 1,
            },
        ];
        assert_eq!(
            runs_to_byte_ranges(&r, 1024, 0),
            vec![(10 * 1024, 5 * 1024), (100 * 1024, 1024)]
        );
        assert!(runs_to_byte_ranges(
            &[Run {
                vcn: 0,
                lcn: Some(u64::MAX),
                len: 2
            }],
            4096,
            0
        )
        .is_empty());
    }

    #[test]
    fn hostile() {
        // length size 9
        assert!(decode_runlist(&[0x19, 1, 2, 3, 4, 5, 6, 7, 8, 9, 0x01, 0], 0).is_err());
        // length size 0
        assert!(decode_runlist(&[0x10, 0x01, 0x00], 0).is_err());
        // offset size 9
        assert!(decode_runlist(&[0x91, 0x01, 1, 2, 3, 4, 5, 6, 7, 8, 9, 0], 0).is_err());
        // zero length
        assert!(decode_runlist(&[0x11, 0x00, 0x10, 0x00], 0).is_err());
        // lcn underflow: first run delta -1
        assert!(decode_runlist(&[0x11, 0x01, 0xff, 0x00], 0).is_err());
        // second run goes below zero
        assert!(decode_runlist(&[0x11, 0x01, 0x05, 0x11, 0x01, 0xf0, 0x00], 0).is_err());
        // truncated
        assert!(decode_runlist(&[0x21, 0x04, 0x00], 0).is_err());
        assert!(decode_runlist(&[0x44], 0).is_err());
        // huge single length
        assert!(decode_runlist(&[0x08, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0x7f, 0x00], 0).is_err());
    }

    #[test]
    fn cumulative_limit() {
        // 8-byte lcn deltas that overflow i64 accumulation
        let mut b = vec![0x81, 0x01];
        b.extend_from_slice(&[0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0x7f]);
        b.extend_from_slice(&[0x81, 0x01]);
        b.extend_from_slice(&[0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0x7f]);
        b.push(0);
        assert!(decode_runlist(&b, 0).is_err());
        // sparse runs of 2^39 clusters (00 00 00 00 80): two reach the 2^40 cap exactly, a third exceeds it
        let r = [0x05, 0x00, 0x00, 0x00, 0x00, 0x80];
        let mut two = [&r[..], &r[..]].concat();
        two.push(0);
        assert_eq!(decode_runlist(&two, 0).unwrap().len(), 2);
        let mut three = [&r[..], &r[..], &r[..]].concat();
        three.push(0);
        assert!(decode_runlist(&three, 0).is_err());
        // start vcn near the cap
        assert!(decode_runlist(&[0x11, 0x02, 0x00], MAX_CLUSTERS - 1).is_err());
    }
}
