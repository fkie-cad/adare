//! The only I/O in the NTFS module: a `ReadAt` source, the $MFT runlist, and the volume-level
//! operations (walk, list_dir, read_data, resolve) built on the pure parsers.
//!
//! Not handled (deliberately; each returns an error or flags the file, never wrong bytes):
//! EFS encryption, WOF files with LZX, dedup stores, cloud-file placeholders, $UpCase-based case folding,
//! non-resident $ATTRIBUTE_LIST spread over several fragments, resident-only directory trees
//! reachable solely through subnode pointers (we scan every in-use INDX block instead).

use super::attr::*;
use super::boot::{parse_boot, Boot};
use super::compress::{compact_info, lznt1, xpress_huffman};
use super::index::{parse_index_root, parse_indx_block};
use super::record::{parse_record_raw, Record};
use super::runlist::{find_run, runs_to_byte_ranges, total_clusters, Run};
use super::{le32, le64, Error, MftRef, Result};
use std::collections::{HashMap, HashSet};
use std::io::Write;

pub const ROOT_RECORD: u64 = 5;
const MAX_EXT_RECORDS: usize = 512;
const MAX_ATTR_BYTES: u64 = 64 << 20;
/// `read_data` refuses streams above this; use `read_data_to` for bigger ones.
pub const MAX_READ_DATA: u64 = 1 << 30;
const CHUNK: u64 = 1 << 20;
const MAX_PATH_DEPTH: usize = 512;
const MAX_INDEX_BLOCKS: u64 = 1 << 24;
const MAX_WALK_ERRORS: usize = 10_000;

/// Random-access source; offsets are relative to the start of the NTFS volume (partition).
pub trait ReadAt: Send {
    fn read_at(&mut self, off: u64, buf: &mut [u8]) -> std::io::Result<()>;
}

#[cfg(unix)]
impl ReadAt for std::fs::File {
    fn read_at(&mut self, off: u64, buf: &mut [u8]) -> std::io::Result<()> {
        std::os::unix::fs::FileExt::read_exact_at(self, buf, off)
    }
}

/// In-memory volume image.
pub struct MemVolume(pub Vec<u8>);
impl ReadAt for MemVolume {
    fn read_at(&mut self, off: u64, buf: &mut [u8]) -> std::io::Result<()> {
        let end = off.checked_add(buf.len() as u64).filter(|&e| e <= self.0.len() as u64);
        match end {
            Some(e) => {
                buf.copy_from_slice(&self.0[off as usize..e as usize]);
                Ok(())
            }
            None => Err(std::io::Error::new(
                std::io::ErrorKind::UnexpectedEof,
                "read past end of image",
            )),
        }
    }
}

/// Fill `buf` from the logical byte offset `off` of the stream described by `runs`
/// (sparse runs read as zeros; an unmapped VCN is an error).
fn read_runs(r: &mut dyn ReadAt, runs: &[Run], cs: u64, off: u64, buf: &mut [u8]) -> Result<()> {
    let mut done = 0usize;
    while done < buf.len() {
        let pos = off
            .checked_add(done as u64)
            .ok_or(Error::Corrupt("stream offset overflow"))?;
        let (vcn, in_cl) = (pos / cs, pos % cs);
        let (run, k) = find_run(runs, vcn).ok_or(Error::Corrupt("read of unmapped VCN"))?;
        let left = (run.len - k)
            .checked_mul(cs)
            .ok_or(Error::Corrupt("run size overflow"))?
            - in_cl;
        let n = (buf.len() - done).min(left.min(usize::MAX as u64) as usize);
        match run.lcn {
            None => buf[done..done + n].fill(0),
            Some(l) => {
                let dev = (l + k)
                    .checked_mul(cs)
                    .and_then(|d| d.checked_add(in_cl))
                    .ok_or(Error::Corrupt("device offset overflow"))?;
                r.read_at(dev, &mut buf[done..done + n])?;
            }
        }
        done += n;
    }
    Ok(())
}

#[derive(Debug, Clone)]
pub struct FileInfo {
    pub record: u64,
    pub seq: u16,
    pub is_dir: bool,
    /// One path per hard link ('/'-separated, root = "/"); names whose parent directory is missing or whose parent reference is stale (sequence number mismatch) are "/$Orphan/<record>/<name>".
    pub paths: Vec<String>,
    /// Real size of the unnamed $DATA.
    pub size: u64,
    /// Named $DATA streams (name, size).
    pub streams: Vec<(String, u64)>,
    pub si: Option<StandardInfo>,
    pub reparse_tag: Option<u32>,
    /// Among "compressed", "encrypted", "sparse", "reparse", "wof", "cloud", "resident".
    pub flags: Vec<&'static str>,
}

pub struct Volume {
    r: Box<dyn ReadAt>,
    pub boot: Boot,
    pub cluster_size: u32,
    pub mft_record_size: u32,
    pub index_record_size: u32,
    /// Merged runlist of $MFT's unnamed $DATA.
    pub mft_runs: Vec<Run>,
    /// Real size of the $MFT stream.
    pub mft_size: u64,
    /// Per-record problems seen by the last `walk()` (record, error), capped.
    pub walk_errors: Vec<(u64, Error)>,
    /// MFT records read in advance by `walk`: number of the first, raw bytes
    ahead: (u64, Vec<u8>),
}

/// One directory as read from its index.
struct Dir {
    seq: u16,
    entries: Vec<(String, MftRef)>,
    /// (index block, error) of the blocks in use that could not be read
    damaged: Vec<(u64, Error)>,
}

struct Node {
    seq: u16,
    is_dir: bool,
    /// (parent reference, name) of each hard link worth reporting (DOS-only duplicates removed).
    links: Vec<(MftRef, String)>,
}

/// Drop DOS (8.3) names for which a non-DOS name exists under the same parent; dedupe.
fn pick_links(names: &[(MftRef, String, u8)]) -> Vec<(MftRef, String)> {
    let nondos: HashSet<MftRef> = names.iter().filter(|n| n.2 != NS_DOS).map(|n| n.0).collect();
    let mut out: Vec<(MftRef, String)> = Vec::new();
    for (p, n, ns) in names {
        if *ns == NS_DOS && nondos.contains(p) {
            continue;
        }
        if !out.iter().any(|(pp, nn)| pp == p && nn == n) {
            out.push((*p, n.clone()));
        }
    }
    out
}

/// Path of the directory identity `start` (record + sequence number): None if the record is not in use under that
/// sequence number (a freed and re-used record is another directory), is not a directory, or its chain is broken. The
/// root is accepted whatever sequence number the reference carries.
fn dir_path(nodes: &HashMap<u64, Node>, memo: &mut HashMap<u64, Option<String>>, start: MftRef) -> Option<String> {
    if start.record != ROOT_RECORD && nodes.get(&start.record).is_none_or(|n| n.seq != start.seq) {
        return None;
    }
    let mut chain: Vec<u64> = Vec::new();
    let mut seen: HashSet<u64> = HashSet::new();
    let mut cur = start.record;
    let mut base: Option<String>;
    loop {
        if cur == ROOT_RECORD {
            base = Some(String::new());
            break;
        }
        if let Some(m) = memo.get(&cur) {
            base = m.clone();
            break;
        }
        let ok = chain.len() < MAX_PATH_DEPTH && seen.insert(cur);
        match nodes.get(&cur) {
            Some(n) if ok && n.is_dir && !n.links.is_empty() => {
                chain.push(cur);
                let pr = n.links[0].0;
                if pr.record != ROOT_RECORD && nodes.get(&pr.record).is_none_or(|p| p.seq != pr.seq) {
                    base = None;
                    break;
                }
                cur = pr.record;
            }
            _ => {
                base = None;
                break;
            }
        }
    }
    for &c in chain.iter().rev() {
        base = base.map(|b| format!("{}/{}", b, nodes[&c].links[0].1));
        memo.insert(c, base.clone());
    }
    base
}

fn ci(s: &str) -> String {
    s.to_lowercase()
}

impl Volume {
    /// Read the boot sector and $MFT (record 0, following its $ATTRIBUTE_LIST into extension
    /// records for a fragmented MFT) and decode the MFT runlist.
    pub fn open(mut r: Box<dyn ReadAt>) -> Result<Volume> {
        let mut sect = [0u8; 512];
        r.read_at(0, &mut sect)?;
        let boot = parse_boot(&sect)?;
        let cs = boot.cluster_size as u64;
        let mut raw = vec![0u8; boot.mft_record_size as usize];
        r.read_at(boot.mft_lcn * cs, &mut raw)?;
        let rec0 = parse_record_raw(&raw)?;
        if !rec0.in_use() || rec0.is_extension() {
            return Err(Error::Corrupt("MFT record 0 not a base record in use"));
        }
        let mut v = Volume {
            r,
            cluster_size: boot.cluster_size,
            mft_record_size: boot.mft_record_size,
            index_record_size: boot.index_record_size,
            boot,
            mft_runs: Vec::new(),
            mft_size: 0,
            walk_errors: Vec::new(),
            ahead: (0, Vec::new()),
        };
        // provisional runlist from record 0 alone (enough to reach extension records)
        let (runs, size) = Self::mft_data(&merge_attrs(rec0.attrs.clone())?)?;
        v.mft_runs = runs;
        v.mft_size = size;
        let (runs, size) = Self::mft_data(&v.collect_attrs(0, rec0)?)?;
        v.mft_runs = runs;
        v.mft_size = size;
        Ok(v)
    }

    fn mft_data(attrs: &[FileAttr]) -> Result<(Vec<Run>, u64)> {
        match attrs
            .iter()
            .find(|a| a.type_code == T_DATA && a.name.is_empty())
            .map(|a| &a.data)
        {
            Some(AttrData::NonResident(n)) => Ok((n.runs.clone(), n.size)),
            _ => Err(Error::Corrupt("$MFT has no non-resident unnamed $DATA")),
        }
    }

    /// Call `f(record number, raw bytes)` for every MFT record slot, reading the $MFT in 1 MiB pieces. A slot that cannot
    /// be read is passed as the read error.
    pub(crate) fn for_each_record_raw(&mut self, mut f: impl FnMut(u64, Result<&[u8]>)) {
        let rs = self.mft_record_size as u64;
        let total = self.record_count();
        let per = (CHUNK / rs).max(1);
        let mut buf = vec![0u8; (per * rs) as usize];
        let mut n = 0u64;
        while n < total {
            let k = per.min(total - n);
            let len = (k * rs) as usize;
            if read_runs(
                &mut *self.r,
                &self.mft_runs,
                self.cluster_size as u64,
                n * rs,
                &mut buf[..len],
            )
            .is_ok()
            {
                for i in 0..k {
                    f(n + i, Ok(&buf[(i * rs) as usize..((i + 1) * rs) as usize]));
                }
            } else {
                for i in 0..k {
                    match self.read_record_raw(n + i) {
                        Ok(r) => f(n + i, Ok(&r)),
                        Err(e) => f(n + i, Err(e)),
                    }
                }
            }
            n += k;
        }
    }

    pub fn record_count(&self) -> u64 {
        let vol_bytes = self
            .boot
            .total_sectors
            .saturating_mul(self.boot.bytes_per_sector as u64);
        let by_vol = if vol_bytes == 0 {
            u64::MAX
        } else {
            vol_bytes / self.mft_record_size as u64
        };
        let by_runs =
            total_clusters(&self.mft_runs).saturating_mul(self.cluster_size as u64) / self.mft_record_size as u64;
        (self.mft_size / self.mft_record_size as u64).min(by_vol).min(by_runs)
    }

    /// Volume-relative device offset of MFT record `n`, if it is mapped, not sparse, and lies in
    /// one contiguous piece (a record straddling two fragments yields `None`).
    pub fn record_offset(&self, n: u64) -> Option<u64> {
        let rs = self.mft_record_size as u64;
        let cs = self.cluster_size as u64;
        let off = n.checked_mul(rs)?;
        if off.checked_add(rs)? > self.mft_size {
            return None;
        }
        let (run, k) = find_run(&self.mft_runs, off / cs)?;
        let lcn = run.lcn?;
        let in_cl = off % cs;
        // contiguous within this run?
        if (run.len - k).checked_mul(cs)? - in_cl < rs {
            return None;
        }
        (lcn + k).checked_mul(cs)?.checked_add(in_cl)
    }

    /// Volume-relative byte ranges of every non-sparse $MFT run (adjacent runs merged).
    pub fn mft_byte_ranges(&self) -> Vec<(u64, u64)> {
        runs_to_byte_ranges(&self.mft_runs, self.cluster_size as u64, 0)
    }

    fn read_record_raw(&mut self, n: u64) -> Result<Vec<u8>> {
        let rs = self.mft_record_size as u64;
        let off = n
            .checked_mul(rs)
            .filter(|o| o.saturating_add(rs) <= self.mft_size)
            .ok_or_else(|| Error::NotFound(format!("MFT record {n} beyond $MFT")))?;
        let mut raw = vec![0u8; rs as usize];
        read_runs(&mut *self.r, &self.mft_runs, self.cluster_size as u64, off, &mut raw)?;
        Ok(raw)
    }

    /// Read and parse MFT record `n` (fixup applied; `Error::Fixup` for a torn record,
    /// `Error::BadMagic` for a never-used / zeroed slot).
    pub fn read_record(&mut self, n: u64) -> Result<Record> {
        let rs = self.mft_record_size as usize;
        let ahead = n
            .checked_sub(self.ahead.0)
            .and_then(|i| self.ahead.1.get(i as usize * rs..(i as usize + 1) * rs));
        match ahead {
            Some(raw) => parse_record_raw(raw),
            None => parse_record_raw(&self.read_record_raw(n)?),
        }
    }

    /// Have record `n` and those after it in memory: one read for many records. A piece that cannot be
    /// read as a whole is left to the single reads.
    fn read_ahead(&mut self, n: u64) {
        let rs = self.mft_record_size as u64;
        if n >= self.ahead.0 && n < self.ahead.0 + self.ahead.1.len() as u64 / rs {
            return;
        }
        let count = (CHUNK / rs).max(1).min(self.record_count().saturating_sub(n));
        let mut buf = vec![0u8; (count * rs) as usize];
        if read_runs(&mut *self.r, &self.mft_runs, self.cluster_size as u64, n * rs, &mut buf).is_err() {
            buf.clear();
        }
        self.ahead = (n, buf);
    }

    /// Bytes of a (single-fragment) attribute that has not been merged yet.
    fn attr_value(&mut self, a: &Attr) -> Result<Vec<u8>> {
        match a.resident_value() {
            Some(v) => Ok(v.to_vec()),
            None => {
                let fa = merge_attrs(vec![a.clone()])?.pop().ok_or(Error::Corrupt("attribute"))?;
                self.attr_bytes(&fa, MAX_ATTR_BYTES)
            }
        }
    }

    /// Base-record attributes plus those from the extension records named by its $ATTRIBUTE_LIST,
    /// merged.
    fn collect_attrs(&mut self, n: u64, rec: Record) -> Result<Vec<FileAttr>> {
        let mut attrs = rec.attrs;
        if let Some(al) = attrs.iter().find(|a| a.type_code == T_ATTRIBUTE_LIST).cloned() {
            let list = parse_attribute_list(&self.attr_value(&al)?)?;
            let mut seen: HashSet<u64> = HashSet::new();
            seen.insert(n);
            for e in list {
                if !seen.insert(e.file.record) {
                    continue;
                }
                if seen.len() > MAX_EXT_RECORDS {
                    return Err(Error::Corrupt("too many extension records"));
                }
                let ext = self.read_record(e.file.record)?;
                if !ext.in_use() || ext.base.record != n {
                    return Err(Error::Corrupt("extension record does not belong to its base record"));
                }
                attrs.extend(ext.attrs.into_iter().filter(|a| a.type_code != T_ATTRIBUTE_LIST));
            }
        }
        merge_attrs(attrs)
    }

    /// All attributes of file `n`, including those in extension records, with non-resident
    /// fragments merged into one runlist.
    pub fn attrs_of(&mut self, n: u64) -> Result<Vec<FileAttr>> {
        let rec = self.read_record(n)?;
        if rec.is_extension() {
            return Err(Error::Corrupt("record is an extension record"));
        }
        self.collect_attrs(n, rec)
    }

    // ------------------------------------------------------------------ data

    /// Stream `size` bytes of a non-resident attribute: clusters below the initialized size from
    /// disk (holes as zeros), the rest zeros.
    fn read_nonres_to(&mut self, nr: &NonRes, w: &mut dyn Write) -> Result<u64> {
        let cs = self.cluster_size as u64;
        let size = nr.size;
        let init = nr.init.min(size);
        if total_clusters(&nr.runs).saturating_mul(cs) < size {
            return Err(Error::Corrupt("runlist shorter than data size"));
        }
        let mut buf = vec![0u8; CHUNK.min(size) as usize];
        let mut pos = 0u64;
        while pos < size {
            let n = CHUNK.min(size - pos) as usize;
            let rd = if pos < init {
                (init - pos).min(n as u64) as usize
            } else {
                0
            };
            read_runs(&mut *self.r, &nr.runs, cs, pos, &mut buf[..rd])?;
            buf[rd..n].fill(0);
            w.write_all(&buf[..n]).map_err(|e| Error::Io(e.to_string()))?;
            pos += n as u64;
        }
        Ok(size)
    }

    fn attr_bytes(&mut self, a: &FileAttr, cap: u64) -> Result<Vec<u8>> {
        match &a.data {
            AttrData::Resident(v) => Ok(v.clone()),
            AttrData::NonResident(nr) => {
                if nr.size > cap {
                    return Err(Error::Corrupt("attribute too large"));
                }
                let mut out = Vec::with_capacity(nr.size.min(16 << 20) as usize);
                self.read_nonres_to(nr, &mut out)?;
                Ok(out)
            }
        }
    }

    /// Select the stream's $DATA attribute and refuse anything we cannot return faithfully.
    fn data_attr(&mut self, n: u64, stream: &str) -> Result<FileAttr> {
        let rec = self.read_record(n)?;
        if !rec.in_use() {
            return Err(Error::NotFound(format!("record {n} is not in use")));
        }
        if rec.is_extension() {
            return Err(Error::Corrupt("record is an extension record"));
        }
        let attrs = self.collect_attrs(n, rec)?;
        let want = ci(stream);
        let tag = attrs
            .iter()
            .find(|a| a.type_code == T_REPARSE_POINT)
            .and_then(|a| a.resident())
            .and_then(|v| parse_reparse(v).ok())
            .map(|r| r.tag);
        let si_attrs = attrs
            .iter()
            .find(|a| a.type_code == T_STANDARD_INFORMATION)
            .and_then(|a| a.resident())
            .and_then(|v| parse_standard_information(v).ok())
            .map_or(0, |s| s.attrs);
        let hollow_err = |t: Option<u32>| match t {
            Some(TAG_WOF) => Some(Error::Unsupported("wof")),
            Some(TAG_DEDUP) => Some(Error::Unsupported("dedup")),
            Some(t) if is_cloud_tag(t) => Some(Error::Unsupported("cloud placeholder")),
            _ => None,
        };
        let a = match attrs.into_iter().find(|a| a.type_code == T_DATA && ci(&a.name) == want) {
            Some(a) => a,
            None => {
                if stream.is_empty() {
                    if let Some(e) = hollow_err(tag) {
                        return Err(e);
                    }
                }
                return Err(Error::NotFound(format!("record {n} has no $DATA stream {stream:?}")));
            }
        };
        if a.flags & AF_ENCRYPTED != 0 {
            return Err(Error::Unsupported("encrypted"));
        }
        if stream.is_empty() {
            // a cloud placeholder whose content is not local is refused even if its $DATA claims bytes
            if si_attrs & FA_NOT_LOCAL != 0 && tag.is_some_and(is_cloud_tag) {
                return Err(Error::Unsupported("cloud placeholder"));
            }
            let hollow = match &a.data {
                AttrData::Resident(v) => v.is_empty(),
                AttrData::NonResident(nr) => nr.init == 0 || nr.runs.iter().all(|r| r.lcn.is_none()),
            };
            if hollow {
                if let Some(e) = hollow_err(tag) {
                    return Err(e);
                }
            }
        }
        Ok(a)
    }

    /// Stream the content of `stream` ("" = unnamed) of file `n` into `w`; returns the byte count.
    /// Encrypted streams and stubs whose content is elsewhere are `Error::Unsupported`, never zeros.
    pub fn read_data_to(&mut self, n: u64, stream: &str, w: &mut dyn Write) -> Result<u64> {
        if stream.is_empty() {
            if let Some(size) = self.read_compact_to(n, w)? {
                return Ok(size);
            }
        }
        let a = self.data_attr(n, stream)?;
        match &a.data {
            AttrData::Resident(v) => {
                w.write_all(v).map_err(|e| Error::Io(e.to_string()))?;
                Ok(v.len() as u64)
            }
            AttrData::NonResident(nr) => self.stream_to(&a, nr, w),
        }
    }

    fn stream_to(&mut self, a: &FileAttr, nr: &NonRes, w: &mut dyn Write) -> Result<u64> {
        if a.flags & AF_COMPRESSED != 0 && nr.compression_unit != 0 {
            self.read_compressed_to(nr, w)
        } else {
            self.read_nonres_to(nr, w)
        }
    }

    /// An NTFS-compressed stream. A unit of 2^n clusters is stored whole (every cluster allocated), as
    /// nothing (zeros), or as LZNT1 data in its first clusters.
    fn read_compressed_to(&mut self, nr: &NonRes, w: &mut dyn Write) -> Result<u64> {
        let cs = self.cluster_size as u64;
        if nr.compression_unit > 8 || cs << nr.compression_unit > CHUNK {
            return Err(Error::Corrupt("compression unit"));
        }
        let unit = cs << nr.compression_unit;
        let per_unit = 1u64 << nr.compression_unit;
        let mut plain = vec![0u8; unit as usize];
        let mut packed = vec![0u8; unit as usize];
        let mut pos = 0u64;
        while pos < nr.size {
            let first = pos / cs;
            let stored = (first..first + per_unit)
                .take_while(|&vcn| find_run(&nr.runs, vcn).is_some_and(|(r, _)| r.lcn.is_some()))
                .count() as u64;
            if pos >= nr.init || stored == 0 {
                plain.fill(0);
            } else if stored == per_unit {
                read_runs(&mut *self.r, &nr.runs, cs, pos, &mut plain)?;
            } else {
                let data = &mut packed[..(stored * cs) as usize];
                read_runs(&mut *self.r, &nr.runs, cs, pos, data)?;
                lznt1(data, &mut plain)?;
            }
            if pos < nr.init && nr.init < pos + unit {
                plain[(nr.init - pos) as usize..].fill(0);
            }
            let n = (nr.size - pos).min(unit) as usize;
            w.write_all(&plain[..n]).map_err(|e| Error::Io(e.to_string()))?;
            pos += n as u64;
        }
        Ok(nr.size)
    }

    /// Content of a file that Windows stores compact: chunks in its `WofCompressedData` stream.
    /// `None` if file `n` is not such a file.
    fn read_compact_to(&mut self, n: u64, w: &mut dyn Write) -> Result<Option<u64>> {
        let attrs = self.attrs_of(n)?;
        let Some(reparse) = attrs
            .iter()
            .find(|a| a.type_code == T_REPARSE_POINT)
            .and_then(|a| a.resident())
        else {
            return Ok(None);
        };
        if parse_reparse(reparse)?.tag != TAG_WOF {
            return Ok(None);
        }
        let chunk = compact_info(reparse)?.chunk;
        let size = attrs
            .iter()
            .find(|a| a.type_code == T_DATA && a.name.is_empty())
            .map_or(0, |a| a.size());
        if size == 0 {
            return Ok(Some(0));
        }
        let packed = attrs
            .iter()
            .find(|a| a.type_code == T_DATA && a.name == "WofCompressedData")
            .ok_or(Error::Corrupt("compact file without its data"))?;
        let packed = self.attr_bytes(packed, MAX_READ_DATA)?;
        // a table of where chunks 1.. begin, counted from its end, then the chunks
        let chunks = size.div_ceil(chunk) as usize;
        let width = if size > u32::MAX as u64 { 8 } else { 4 };
        let table = (chunks - 1)
            .checked_mul(width)
            .filter(|&t| t <= packed.len())
            .ok_or(Error::Corrupt("chunk table of a compact file"))?;
        let begin = |i: usize| match (i, width) {
            (0, _) => 0,
            (_, 4) => le32(&packed, (i - 1) * 4) as usize,
            _ => le64(&packed, (i - 1) * 8) as usize,
        };
        let mut plain = vec![0u8; chunk as usize];
        for i in 0..chunks {
            let out = &mut plain[..chunk.min(size - i as u64 * chunk) as usize];
            let end = if i + 1 < chunks {
                begin(i + 1)
            } else {
                packed.len() - table
            };
            let data = packed[table..]
                .get(begin(i)..end)
                .ok_or(Error::Corrupt("chunk of a compact file"))?;
            if data.len() == out.len() {
                out.copy_from_slice(data);
            } else {
                xpress_huffman(data, out)?;
            }
            w.write_all(out).map_err(|e| Error::Io(e.to_string()))?;
        }
        Ok(Some(size))
    }

    /// Whole stream in memory (refuses streams above `MAX_READ_DATA`; use `read_data_to`).
    pub fn read_data(&mut self, n: u64, stream: &str) -> Result<Vec<u8>> {
        let size = self
            .attrs_of(n)?
            .iter()
            .find(|a| a.type_code == T_DATA && ci(&a.name) == ci(stream))
            .map_or(0, |a| a.size());
        if size > MAX_READ_DATA {
            return Err(Error::Unsupported("stream too large for read_data; use read_data_to"));
        }
        let mut out = Vec::with_capacity(size.min(16 << 20) as usize);
        self.read_data_to(n, stream, &mut out)?;
        Ok(out)
    }

    // ------------------------------------------------------------- directories

    /// Entries of directory `n`: $INDEX_ROOT plus every in-use INDX block of $INDEX_ALLOCATION
    /// ($BITMAP consulted when present). DOS-only duplicates of a WIN32 name are dropped; deduped.
    pub fn list_dir(&mut self, n: u64) -> Result<Vec<(String, MftRef)>> {
        let d = self.read_dir(n)?;
        match d.damaged.into_iter().next() {
            Some((_, e)) => Err(e),
            None => Ok(d.entries),
        }
    }

    /// As `list_dir`, but an index block that is marked in use and not (completely) written is noted and the rest read.
    fn read_dir(&mut self, n: u64) -> Result<Dir> {
        let rec = self.read_record(n)?;
        if !rec.in_use() || !rec.is_dir() {
            return Err(Error::Corrupt("not an in-use directory"));
        }
        let seq = rec.seq;
        let mut damaged = Vec::new();
        let attrs = self.collect_attrs(n, rec)?;
        let i30 = |t: u32| attrs.iter().find(|a| a.type_code == t && a.name == "$I30");
        let root = i30(T_INDEX_ROOT)
            .and_then(|a| a.resident())
            .ok_or(Error::Corrupt("directory has no $INDEX_ROOT"))?;
        let root = parse_index_root(root)?;
        let mut found: Vec<(String, MftRef, u8)> = Vec::new();
        let mut take = |node: &super::index::IndexNode| {
            for e in &node.entries {
                if let Some(f) = &e.name {
                    found.push((f.name.clone(), e.file, f.namespace));
                }
            }
        };
        take(&root);
        if let Some(ia) = i30(T_INDEX_ALLOCATION) {
            let AttrData::NonResident(nr) = &ia.data else {
                return Err(Error::Corrupt("resident $INDEX_ALLOCATION"));
            };
            let bm = match i30(T_BITMAP) {
                Some(b) => Some(self.attr_bytes(b, MAX_ATTR_BYTES)?),
                None => None,
            };
            let bs = match root.root.as_ref().map(|r| r.block_size) {
                Some(b) if b >= 512 && b.is_power_of_two() && b <= 1 << 20 => b as u64,
                _ => self.index_record_size as u64,
            };
            let vol_bytes = self
                .boot
                .total_sectors
                .saturating_mul(self.boot.bytes_per_sector as u64);
            let blocks = nr.size / bs;
            if blocks > MAX_INDEX_BLOCKS || (vol_bytes != 0 && nr.size > vol_bytes) {
                return Err(Error::Corrupt("too many index blocks"));
            }
            let cs = self.cluster_size as u64;
            let mut raw = vec![0u8; bs as usize];
            for i in 0..blocks {
                let in_use = match &bm {
                    Some(b) => b.get((i / 8) as usize).is_some_and(|x| x >> (i % 8) & 1 == 1),
                    None => true,
                };
                if !in_use {
                    continue;
                }
                read_runs(&mut *self.r, &nr.runs, cs, i * bs, &mut raw)?;
                match parse_indx_block(&raw) {
                    Ok(node) => take(&node),
                    // without a bitmap, never-used (zeroed) blocks are expected
                    Err(Error::BadMagic(_)) if bm.is_none() => {}
                    // what a copy of a running system can show: marked in use, not written yet or torn
                    Err(e @ (Error::BadMagic(_) | Error::Fixup(_))) => damaged.push((i, e)),
                    Err(e) => return Err(e),
                }
            }
        }
        let nondos: HashSet<u64> = found.iter().filter(|f| f.2 != NS_DOS).map(|f| f.1.record).collect();
        let mut seen: HashSet<(u64, String)> = HashSet::new();
        let mut out = Vec::new();
        for (name, r, ns) in found {
            if ns == NS_DOS && nondos.contains(&r.record) {
                continue;
            }
            // the root directory's index lists itself as "."
            if name == "." && r.record == n {
                continue;
            }
            if seen.insert((r.record, name.clone())) {
                out.push((name, r));
            }
        }
        Ok(Dir {
            seq,
            entries: out,
            damaged,
        })
    }

    /// The entry `name` of directory `dir` (exact case first, else case-insensitive); `path` is only for messages.
    /// When an index block of the directory is damaged, the readable blocks are used and, if the name is not in them,
    /// the MFT: the $FILE_NAME attributes that name this directory as their parent.
    pub fn lookup(&mut self, dir: u64, name: &str, path: &str) -> Result<Option<MftRef>> {
        let d = self.read_dir(dir)?;
        let want = ci(name);
        let hit = d
            .entries
            .iter()
            .find(|(n, _)| n == name)
            .or_else(|| d.entries.iter().find(|(n, _)| ci(n) == want));
        if let Some((_, r)) = hit {
            return Ok(Some(*r));
        }
        let Some((block, why)) = d.damaged.first() else {
            return Ok(None);
        };
        match self.child_in_mft(MftRef { record: dir, seq: d.seq }, name) {
            Some(r) => Ok(Some(r)),
            None => Err(Error::NotFound(format!(
                "{name:?}: not in the readable part of the index of directory {path:?} (record {dir}), whose block {block} is damaged ({why}), and no MFT record names it"
            ))),
        }
    }

    /// The file whose base record (or an extension of it) has a $FILE_NAME `name` with parent `dir` (any sequence number
    /// for the root, as in `walk`). Of several, an exact-case name wins, then the record written last.
    fn child_in_mft(&mut self, dir: MftRef, name: &str) -> Option<MftRef> {
        let want = ci(name);
        // (exact case, $LogFile LSN, record that holds the name, its base reference)
        let mut hits: Vec<(bool, u64, MftRef, MftRef)> = Vec::new();
        self.for_each_record_raw(|n, raw| {
            let Ok(rec) = raw.and_then(parse_record_raw) else {
                return;
            };
            if !rec.in_use() {
                return;
            }
            for a in rec.attrs.iter().filter(|a| a.type_code == T_FILE_NAME) {
                let Some(Ok(f)) = a.resident_value().map(parse_file_name) else {
                    continue;
                };
                if f.namespace == NS_DOS
                    || f.parent.record != dir.record
                    || (dir.record != ROOT_RECORD && f.parent.seq != dir.seq)
                    || ci(&f.name) != want
                {
                    continue;
                }
                hits.push((
                    f.name == name,
                    rec.lsn,
                    MftRef {
                        record: n,
                        seq: rec.seq,
                    },
                    rec.base,
                ));
            }
        });
        hits.sort_by_key(|h| std::cmp::Reverse((h.0, h.1)));
        hits.into_iter().find_map(|(_, _, own, base)| {
            if base.to_raw() == 0 {
                return (own.record != dir.record).then_some(own);
            }
            let b = self.read_record(base.record).ok()?;
            (b.in_use() && !b.is_extension() && b.seq == base.seq).then_some(base)
        })
    }

    /// Resolve an absolute '/'-separated path (case-insensitive; real NTFS folds with $UpCase,
    /// this uses Unicode lowercase) to a record number.
    pub fn resolve(&mut self, path: &str) -> Result<u64> {
        let mut cur = ROOT_RECORD;
        let mut walked = String::new();
        for comp in path.split('/').filter(|c| !c.is_empty() && *c != ".") {
            let here = if walked.is_empty() { "/" } else { &walked };
            match self.lookup(cur, comp, here)? {
                Some(r) => cur = r.record,
                None => return Err(Error::NotFound(format!("{comp:?} in {path:?}"))),
            }
            walked.push('/');
            walked.push_str(comp);
        }
        Ok(cur)
    }

    // -------------------------------------------------------------------- walk

    fn note_err(&mut self, n: u64, e: Error) {
        if self.walk_errors.len() < MAX_WALK_ERRORS {
            self.walk_errors.push((n, e));
        }
    }

    /// Metadata of file `n` without its paths.
    pub fn info(&mut self, n: u64) -> Result<FileInfo> {
        let rec = self.read_record(n)?;
        if !rec.in_use() || rec.is_extension() {
            return Err(Error::NotFound(format!("record {n} is not in use")));
        }
        let (seq, is_dir) = (rec.seq, rec.is_dir());
        let attrs = self.collect_attrs(n, rec)?;
        Ok(self.describe(n, seq, is_dir, &attrs).0)
    }

    /// What the attributes of record `n` say, and its names (parent, name, namespace).
    #[allow(clippy::type_complexity)]
    fn describe(
        &mut self,
        n: u64,
        seq: u16,
        is_dir: bool,
        attrs: &[FileAttr],
    ) -> (FileInfo, Vec<(MftRef, String, u8)>) {
        let mut info = FileInfo {
            record: n,
            seq,
            is_dir,
            paths: vec![],
            size: 0,
            streams: vec![],
            si: None,
            reparse_tag: None,
            flags: vec![],
        };
        let mut nm: Vec<(MftRef, String, u8)> = Vec::new();
        let mut aflags = 0u16;
        let mut resident = false;
        for a in attrs {
            match (a.type_code, a.resident()) {
                (T_STANDARD_INFORMATION, Some(v)) if info.si.is_none() => info.si = parse_standard_information(v).ok(),
                (T_FILE_NAME, Some(v)) => match parse_file_name(v) {
                    Ok(f) => nm.push((f.parent, f.name, f.namespace)),
                    Err(e) => self.note_err(n, e),
                },
                (T_REPARSE_POINT, Some(v)) => info.reparse_tag = parse_reparse(v).ok().map(|r| r.tag),
                (T_DATA, _) if a.name.is_empty() => {
                    info.size = a.size();
                    aflags = a.flags;
                    resident = a.resident().is_some();
                }
                (T_DATA, _) => info.streams.push((a.name.clone(), a.size())),
                _ => {}
            }
        }
        let fa = info.si.as_ref().map_or(0, |s| s.attrs);
        for (cond, name) in [
            (aflags & AF_COMPRESSED != 0 || fa & FA_COMPRESSED != 0, "compressed"),
            (aflags & AF_ENCRYPTED != 0 || fa & FA_ENCRYPTED != 0, "encrypted"),
            (aflags & AF_SPARSE != 0 || fa & FA_SPARSE != 0, "sparse"),
            (info.reparse_tag.is_some(), "reparse"),
            (info.reparse_tag == Some(TAG_WOF), "wof"),
            (info.reparse_tag.is_some_and(is_cloud_tag), "cloud"),
            (resident && !is_dir, "resident"),
        ] {
            if cond {
                info.flags.push(name);
            }
        }
        (info, nm)
    }

    /// Enumerate every in-use base record with its paths (see `FileInfo`). Records that cannot be
    /// read or parsed are skipped and listed in `walk_errors` (never-used zeroed slots silently).
    ///
    /// A name's parent is the directory its `$FILE_NAME` parent reference names: the record must be in use, be a
    /// directory, and carry the sequence number of the reference (the root is accepted whatever its reference says).
    /// A mismatch means the directory was freed and its record re-used, so the name is reported as an orphan,
    /// "/$Orphan/<record>/<name>", never under the record's present occupant. (Allocated files of a consistent volume
    /// always match.)
    pub fn walk(&mut self) -> Result<Vec<FileInfo>> {
        self.walk_errors.clear();
        let mut infos: Vec<FileInfo> = Vec::new();
        let mut names: Vec<Vec<(MftRef, String, u8)>> = Vec::new();
        let mut nodes: HashMap<u64, Node> = HashMap::new();
        for n in 0..self.record_count() {
            self.read_ahead(n);
            let rec = match self.read_record(n) {
                Ok(r) => r,
                Err(Error::BadMagic(_)) => continue,
                Err(e) => {
                    self.note_err(n, e);
                    continue;
                }
            };
            if !rec.in_use() || rec.is_extension() {
                continue;
            }
            let (seq, is_dir) = (rec.seq, rec.is_dir());
            let attrs = match self.collect_attrs(n, rec) {
                Ok(a) => a,
                Err(e) => {
                    self.note_err(n, e);
                    continue;
                }
            };
            let (info, nm) = self.describe(n, seq, is_dir, &attrs);
            nodes.insert(
                n,
                Node {
                    seq,
                    is_dir,
                    links: pick_links(&nm),
                },
            );
            names.push(nm);
            infos.push(info);
        }
        self.ahead = (0, Vec::new());
        let mut memo: HashMap<u64, Option<String>> = HashMap::new();
        for info in infos.iter_mut() {
            if info.record == ROOT_RECORD {
                info.paths.push("/".to_string());
                continue;
            }
            let links = nodes[&info.record].links.clone();
            for (parent, name) in links {
                info.paths.push(match dir_path(&nodes, &mut memo, parent) {
                    Some(base) => format!("{base}/{name}"),
                    None => format!("/$Orphan/{}/{}", info.record, name),
                });
            }
        }
        Ok(infos)
    }
}

#[cfg(test)]
mod tests {
    use super::super::testutil::*;
    use super::*;

    fn open(frag: bool) -> Volume {
        Volume::open(Box::new(MemVolume(synth_volume(frag)))).unwrap()
    }
    fn names(v: &[(String, MftRef)]) -> Vec<String> {
        let mut n: Vec<String> = v.iter().map(|x| x.0.clone()).collect();
        n.sort();
        n
    }

    #[test]
    fn open_geometry() {
        let v = open(false);
        assert_eq!(
            (v.cluster_size, v.mft_record_size, v.index_record_size),
            (1024, 1024, 4096)
        );
        assert_eq!(v.record_count(), 32);
        assert_eq!(v.mft_runs.len(), 1);
        assert_eq!(v.mft_byte_ranges(), vec![(4096, 32768)]);
        assert_eq!(v.record_offset(0), Some(4096));
        assert_eq!(v.record_offset(18), Some(4096 + 18 * 1024));
        assert_eq!(v.record_offset(31), Some(4096 + 31 * 1024));
        assert_eq!(v.record_offset(32), None);
        assert_eq!(v.record_offset(u64::MAX), None);
    }

    #[test]
    fn fragmented_mft_via_attribute_list() {
        let mut v = open(true);
        assert_eq!(v.mft_runs.len(), 2);
        assert_eq!(v.mft_size, 32 * 1024);
        assert_eq!(v.mft_byte_ranges(), vec![(4096, 16384), (100 * 1024, 16384)]);
        assert_eq!(v.record_offset(15), Some(4096 + 15 * 1024));
        assert_eq!(v.record_offset(16), Some(100 * 1024));
        assert_eq!(v.record_offset(18), Some(102 * 1024));
        // records beyond the first fragment are reachable
        assert_eq!(v.read_record(18).unwrap().record_number, Some(18));
        assert_eq!(names(&v.list_dir(17).unwrap()), vec!["ntoskrnl.exe", "zzz.dll"]);
        let a = v.attrs_of(0).unwrap();
        let d = a.iter().find(|a| a.type_code == T_DATA).unwrap();
        match &d.data {
            AttrData::NonResident(n) => assert_eq!(n.runs.len(), 2),
            _ => panic!(),
        }
        assert_eq!(v.read_data(19, "").unwrap(), b"hello");
        // the extension record 15 is not reported as a file
        assert!(!v.walk().unwrap().iter().any(|f| f.record == 15));
    }

    /// Regression (hardening for OneDrive volumes): a cloud placeholder whose content is not local is refused, never
    /// returned as whatever the disk holds under its (sparse / stale) $DATA; the flag is reported.
    #[test]
    fn cloud_placeholder_is_refused() {
        let mut v = open(false);
        assert_eq!(v.read_data(31, ""), Err(Error::Unsupported("cloud placeholder")));
        let mut sink = Vec::new();
        assert_eq!(
            v.read_data_to(31, "", &mut sink),
            Err(Error::Unsupported("cloud placeholder"))
        );
        assert!(sink.is_empty());
        let f = v.walk().unwrap().into_iter().find(|f| f.record == 31).unwrap();
        assert!(
            f.flags.contains(&"cloud") && f.flags.contains(&"reparse"),
            "{:?}",
            f.flags
        );
        assert!(
            is_cloud_tag(0x9000_001A)
                && is_cloud_tag(0x9000_F01A)
                && !is_cloud_tag(TAG_WOF)
                && !is_cloud_tag(0x9000_001B)
        );
    }

    /// Regression (Windows 11 volume): a real root's $I30 contains a "." entry pointing at itself; `list_dir` must not
    /// report it as a child (and `resolve` of it keeps working through the "." path component rule).
    #[test]
    fn root_dot_entry_is_not_a_child() {
        let mut v = open(false);
        assert!(!v.list_dir(5).unwrap().iter().any(|(n, _)| n == "."));
        assert_eq!(v.resolve("/./Windows").unwrap(), 16);
    }

    /// Regression (found reviewing the real-volume cases: Windows writes this shape for a fragmented $MFT): an extension record of $MFT itself has base
    /// reference (record 0, seq 1), which is non-zero as a reference but has `record == 0`; it must not be taken for a
    /// base record, so a fragmented $MFT's walk is clean (no spurious walk error / nameless file for the extension).
    #[test]
    fn mft_extension_record_is_not_a_base_record_and_walk_is_clean() {
        let mut v = open(true);
        let r = v.read_record(15).unwrap();
        assert!(r.is_extension(), "base {:?}", r.base);
        let files = v.walk().unwrap();
        assert!(v.walk_errors.is_empty(), "{:?}", v.walk_errors);
        // only the nameless reserved records 12..14 (in use, no $FILE_NAME) may lack a path; the extension record 15 is gone
        let nameless: Vec<u64> = files.iter().filter(|f| f.paths.is_empty()).map(|f| f.record).collect();
        assert_eq!(nameless, vec![12, 13, 14]);
    }

    /// /Windows/System32 with two index blocks in use: block 0 (zzz.dll) is then damaged, block 1 (stale.dll) stays good.
    /// ntoskrnl.exe is in the index root.
    fn damaged_system32(damage: fn(&mut [u8])) -> Vec<u8> {
        let mut img = synth_volume(false);
        let rec = 4 * 1024 + 17 * 1024;
        let bitmap = (rec..rec + 1024)
            .step_by(8)
            .find(|&o| img[o..o + 4] == T_BITMAP.to_le_bytes())
            .unwrap();
        let value = bitmap + u16::from_le_bytes([img[bitmap + 0x14], img[bitmap + 0x15]]) as usize;
        assert_eq!(img[value], 0x01);
        img[value] = 0x03;
        damage(&mut img[50 * 1024..50 * 1024 + 4096]);
        img
    }

    #[test]
    fn resolve_goes_around_a_damaged_index_block() {
        let unwritten: fn(&mut [u8]) = |b| b.fill(0);
        let torn: fn(&mut [u8]) = |b| b[4095] ^= 0xff;
        for (damage, magic) in [(unwritten, true), (torn, false)] {
            let mut v = Volume::open(Box::new(MemVolume(damaged_system32(damage)))).unwrap();
            // listing still says that it is incomplete
            let e = v.list_dir(17).unwrap_err();
            assert!(
                if magic {
                    e == Error::BadMagic("INDX")
                } else {
                    matches!(e, Error::Fixup(_))
                },
                "{e}"
            );
            assert_eq!(
                v.resolve("/Windows/System32/ntoskrnl.exe").unwrap(),
                18,
                "name in the index root"
            );
            assert_eq!(
                v.resolve("/Windows/System32/stale.dll").unwrap(),
                28,
                "name in the good block"
            );
            assert_eq!(
                v.resolve("/Windows/System32/zzz.dll").unwrap(),
                27,
                "name only in the damaged block"
            );
            assert_eq!(v.resolve("/windows/system32/ZZZ.DLL").unwrap(), 27);
            let e = v.resolve("/Windows/System32/nope").unwrap_err().to_string();
            assert!(
                e.contains("nope") && e.contains("/Windows/System32") && e.contains("block 0 is damaged"),
                "{e}"
            );
        }
        // the record was freed and is another directory now: names with the old sequence number are not its children
        let mut img = damaged_system32(unwritten);
        img[4 * 1024 + 17 * 1024 + 0x10] = 2;
        let mut v = Volume::open(Box::new(MemVolume(img))).unwrap();
        assert!(matches!(
            v.resolve("/Windows/System32/zzz.dll"),
            Err(Error::NotFound(_))
        ));
    }

    #[test]
    fn list_dir_and_resolve() {
        let mut v = open(false);
        let root = names(&v.list_dir(5).unwrap());
        // (the synthetic root index carries the "." self entry real roots have; it is not a child)
        assert_eq!(
            root,
            vec![
                "$MFT",
                "LongFileName.txt",
                "Windows",
                "comp.bin",
                "enc.bin",
                "link.exe",
                "small.txt",
                "sparse.bin",
                "wof.bin"
            ]
        );
        // subnode child block is scanned, stale (bitmap-clear) block is not
        let sys = v.list_dir(17).unwrap();
        assert_eq!(names(&sys), vec!["ntoskrnl.exe", "zzz.dll"]);
        assert_eq!(v.resolve("/").unwrap(), 5);
        assert_eq!(v.resolve("/Windows/System32/ntoskrnl.exe").unwrap(), 18);
        assert_eq!(v.resolve("/windows/SYSTEM32/NtOsKrNl.ExE").unwrap(), 18);
        assert_eq!(v.resolve("Windows//System32/zzz.dll").unwrap(), 27);
        assert_eq!(v.resolve("/longfilename.txt").unwrap(), 26);
        assert!(matches!(v.resolve("/Windows/nope"), Err(Error::NotFound(_))));
        assert!(v.resolve("/small.txt/x").is_err()); // not a directory
        assert!(v.list_dir(19).is_err());
        assert!(v.list_dir(30).is_err());
        assert!(v.list_dir(1000).is_err());
    }

    #[test]
    fn walk_paths_and_flags() {
        let mut v = open(false);
        let all = v.walk().unwrap();
        let by = |r: u64| {
            all.iter()
                .find(|f| f.record == r)
                .unwrap_or_else(|| panic!("record {r}"))
        };
        assert_eq!(by(5).paths, vec!["/"]);
        assert_eq!(by(0).paths, vec!["/$MFT"]);
        assert_eq!(by(0).size, 32 * 1024);
        assert_eq!(by(11).paths, vec!["/$Extend"]);
        assert!(by(11).is_dir);
        assert!(by(12).paths.is_empty()); // reserved, in use, nameless
        assert_eq!(by(16).paths, vec!["/Windows"]);
        assert_eq!(by(17).paths, vec!["/Windows/System32"]);
        // hard links: one path each
        assert_eq!(by(18).paths, vec!["/Windows/System32/ntoskrnl.exe", "/link.exe"]);
        assert_eq!((by(18).size, by(18).seq, by(18).is_dir), (3000, 1, false));
        assert_eq!(by(18).si.as_ref().unwrap().attrs, 0x20);
        // DOS name suppressed
        assert_eq!(by(26).paths, vec!["/LongFileName.txt"]);
        // ADS + resident
        assert_eq!(by(19).streams, vec![("zone".to_string(), 1)]);
        assert_eq!(by(19).size, 5);
        assert_eq!(by(19).flags, vec!["resident"]);
        assert!(by(20).flags.contains(&"compressed"));
        assert!(by(25).flags.contains(&"sparse"));
        assert!(by(29).flags.contains(&"encrypted"));
        assert!(by(21).flags.contains(&"wof") && by(21).flags.contains(&"reparse"));
        assert_eq!(by(21).reparse_tag, Some(TAG_WOF));
        // orphan: parent record 30 is not in use
        assert_eq!(by(22).paths, vec!["/$Orphan/22/lost.txt"]);
        // parent cycle terminates and yields orphans
        assert_eq!(by(23).paths, vec!["/$Orphan/23/a"]);
        assert_eq!(by(24).paths, vec!["/$Orphan/24/b"]);
        // an INDX-stale name is still a real file by its own $FILE_NAME
        assert_eq!(by(27).paths, vec!["/Windows/System32/zzz.dll"]);
        assert!(v.walk_errors.is_empty(), "{:?}", v.walk_errors);
    }

    /// A name whose parent reference carries another sequence number than the directory now in that record (the directory
    /// was freed and the record re-used) is an orphan, not a path under the new occupant; the root is accepted whatever
    /// sequence number its references carry.
    #[test]
    fn walk_parent_sequence_mismatch_is_an_orphan() {
        let mut img = synth_volume(false);
        let rec = |n: u32, parent: u64, name: &str| {
            file_record(
                n,
                1,
                crate::ntfs::record::FR_IN_USE,
                0,
                &[
                    res_attr(T_STANDARD_INFORMATION, "", 1, &si_value(0x20)),
                    res_attr(T_FILE_NAME, "", 2, &fname_value(parent, name, NS_WIN32, 0x20, 0, 0)),
                    res_attr(T_DATA, "", 3, b"MZ"),
                ],
                1024,
            )
        };
        // 27: parent reference 17 / seq 2, but System32 (17) has seq 1; 28: parent 17 / seq 1 (valid); 30: root with a odd seq
        for (n, r) in [
            (27usize, rec(27, mref(17, 2), "zzz.dll")),
            (28, rec(28, mref(17, 1), "ok.dll")),
            (30, rec(30, mref(5, 99), "inroot.txt")),
        ] {
            let off = 4 * 1024 + n * 1024;
            img[off..off + 1024].copy_from_slice(&r);
        }
        let mut v = Volume::open(Box::new(MemVolume(img))).unwrap();
        let all = v.walk().unwrap();
        let by = |r: u64| {
            all.iter()
                .find(|f| f.record == r)
                .unwrap_or_else(|| panic!("record {r}"))
        };
        assert_eq!(by(27).paths, vec!["/$Orphan/27/zzz.dll"]);
        assert_eq!(by(28).paths, vec!["/Windows/System32/ok.dll"]);
        assert_eq!(by(30).paths, vec!["/inroot.txt"]);
    }

    #[test]
    fn read_data_variants() {
        let mut v = open(false);
        assert_eq!(v.read_data(19, "").unwrap(), b"hello");
        assert_eq!(v.read_data(19, "zone").unwrap(), b"x");
        assert_eq!(v.read_data(19, "ZONE").unwrap(), b"x");
        assert!(matches!(v.read_data(19, "nope"), Err(Error::NotFound(_))));
        // non-resident: bytes below initialized size from disk, the rest zeros (not the 0xEE on disk)
        let d = v.read_data(18, "").unwrap();
        assert_eq!(d.len(), 3000);
        assert!(d[..2000].iter().enumerate().all(|(i, &b)| b == (i % 251 + 1) as u8));
        assert!(d[2000..].iter().all(|&b| b == 0));
        // streaming variant agrees
        let mut out = Vec::new();
        assert_eq!(v.read_data_to(18, "", &mut out).unwrap(), 3000);
        assert_eq!(out, d);
        // sparse hole
        let s = v.read_data(25, "").unwrap();
        assert_eq!(s.len(), 3072);
        assert!(s[..1024].iter().all(|&b| b == 0xAA));
        assert!(s[1024..2048].iter().all(|&b| b == 0));
        assert!(s[2048..].iter().all(|&b| b == 0xBB));
        // the $MFT itself
        assert_eq!(v.read_data(0, "").unwrap().len(), 32 * 1024);
        // never-silent failures
        assert_eq!(v.read_data(20, "").unwrap(), [0u8; 100]); // a compressed unit without data
        assert_eq!(v.read_data(29, ""), Err(Error::Unsupported("encrypted")));
        assert!(matches!(v.read_data(21, ""), Err(Error::Unsupported(_)))); // compact, without its details
        let mut sink = Vec::new();
        assert!(matches!(v.read_data_to(21, "", &mut sink), Err(Error::Unsupported(_))));
        assert!(sink.is_empty());
        // not in use / unused / out of range
        assert!(v.read_data(30, "").is_err());
        assert!(v.read_data(500, "").is_err());
        assert!(v.read_data(5, "").is_err()); // directory has no unnamed $DATA
    }

    #[test]
    fn dedup_and_empty_wof_stub() {
        // a WOF file whose unnamed $DATA is absent altogether
        let mut img = synth_volume(false);
        let rec = file_record(
            21,
            1,
            1,
            0,
            &[
                res_attr(T_STANDARD_INFORMATION, "", 1, &si_value(0x420)),
                res_attr(T_REPARSE_POINT, "", 9, &reparse_value(TAG_DEDUP, 0)),
            ],
            1024,
        );
        let off = 4096 + 21 * 1024;
        img[off..off + 1024].copy_from_slice(&rec);
        let mut v = Volume::open(Box::new(MemVolume(img))).unwrap();
        assert_eq!(v.read_data(21, ""), Err(Error::Unsupported("dedup")));
    }

    #[test]
    fn torn_record_is_reported_not_parsed() {
        let mut img = synth_volume(false);
        // second sector of record 19 never made it: its tail no longer matches the USN
        img[4096 + 19 * 1024 + 1022] ^= 0xff;
        let mut v = Volume::open(Box::new(MemVolume(img))).unwrap();
        assert!(matches!(v.read_record(19), Err(Error::Fixup(_))));
        let all = v.walk().unwrap();
        assert!(!all.iter().any(|f| f.record == 19));
        assert!(v
            .walk_errors
            .iter()
            .any(|(n, e)| *n == 19 && matches!(e, Error::Fixup(_))));
        assert!(all.iter().any(|f| f.record == 18));
    }

    #[test]
    fn open_rejects_garbage() {
        assert!(Volume::open(Box::new(MemVolume(vec![0u8; 100]))).is_err());
        assert!(Volume::open(Box::new(MemVolume(vec![0u8; 4096]))).is_err());
        let mut img = synth_volume(false);
        img[4096..4100].copy_from_slice(b"BAAD");
        assert!(Volume::open(Box::new(MemVolume(img))).is_err());
        // $MFT record 0 lost its $DATA
        let mut img = synth_volume(false);
        let rec = file_record(
            0,
            1,
            1,
            0,
            &[res_attr(
                T_FILE_NAME,
                "",
                2,
                &fname_value(mref(5, 5), "$MFT", 3, 0, 0, 0),
            )],
            1024,
        );
        img[4096..4096 + 1024].copy_from_slice(&rec);
        assert!(Volume::open(Box::new(MemVolume(img))).is_err());
    }

    #[test]
    fn hostile_runlist_sizes_do_not_allocate_or_hang() {
        // data size 2^50 over a tiny runlist: refused before any read
        let mut img = synth_volume(false);
        let a = nonres_attr(
            T_DATA,
            "",
            3,
            0,
            0,
            0,
            &encode_runs(&[(Some(60), 1)]),
            1 << 50,
            1 << 50,
            1 << 50,
        );
        let rec = file_record(
            19,
            1,
            1,
            0,
            &[
                res_attr(T_FILE_NAME, "", 2, &fname_value(mref(5, 5), "big", 1, 0, 0, 0)),
                a,
            ],
            1024,
        );
        img[4096 + 19 * 1024..4096 + 20 * 1024].copy_from_slice(&rec);
        let mut v = Volume::open(Box::new(MemVolume(img))).unwrap();
        assert!(matches!(
            v.read_data(19, ""),
            Err(Error::Corrupt(_)) | Err(Error::Unsupported(_))
        ));
        let mut sink = Vec::new();
        assert!(v.read_data_to(19, "", &mut sink).is_err());
        assert!(sink.is_empty());
        // $MFT claiming an enormous size is capped by the volume size: walk finishes quickly
        let mut img = synth_volume(false);
        let a = nonres_attr(
            T_DATA,
            "",
            3,
            0,
            0,
            31,
            &encode_runs(&[(Some(4), 32)]),
            1 << 50,
            1 << 50,
            1 << 50,
        );
        let rec = file_record(
            0,
            1,
            1,
            0,
            &[
                res_attr(T_FILE_NAME, "", 2, &fname_value(mref(5, 5), "$MFT", 3, 0, 0, 0)),
                a,
            ],
            1024,
        );
        img[4096..4096 + 1024].copy_from_slice(&rec);
        let mut v = Volume::open(Box::new(MemVolume(img))).unwrap();
        assert!(v.record_count() <= 256 * 512 / 1024);
        let _ = v.walk();
    }

    #[test]
    fn file_readat() {
        use std::io::Write as _;
        let img = synth_volume(false);
        let p = std::env::temp_dir().join(format!("qfm-ntfs-test-{}.img", std::process::id()));
        std::fs::File::create(&p).unwrap().write_all(&img).unwrap();
        let f = std::fs::File::open(&p).unwrap();
        let mut v = Volume::open(Box::new(f)).unwrap();
        assert_eq!(v.resolve("/small.txt").unwrap(), 19);
        let _ = std::fs::remove_file(&p);
    }
}
