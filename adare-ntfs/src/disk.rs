//! Where the bytes come from: a raw image file or an NBD export (`qemu-nbd` on a UNIX socket), and the
//! NTFS partitions on them. Read only.

use crate::ntfs::volume::ReadAt;
use std::io::{self, Read, Write};
use std::os::unix::net::UnixStream;
use std::time::Duration;

const REQUEST: u32 = 0x2560_9513;
const REPLY: u32 = 0x6744_6698;
const READ: u16 = 0;
const DISCONNECT: u16 = 2;
const MAX_READ: usize = 4 << 20;
const SECTOR: u64 = 512;
const MAX_PARTITIONS: u32 = 1024;

fn bad(text: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, text.to_string())
}

fn take<const N: usize>(s: &mut UnixStream) -> io::Result<[u8; N]> {
    let mut b = [0u8; N];
    s.read_exact(&mut b)?;
    Ok(b)
}

/// NBD client: fixed newstyle handshake, simple replies, reads only.
pub struct Nbd {
    stream: UnixStream,
    size: u64,
    handle: u64,
}

impl Nbd {
    pub fn connect(socket: &str, export: &str) -> io::Result<Nbd> {
        let mut s = UnixStream::connect(socket)?;
        s.set_read_timeout(Some(Duration::from_secs(60)))?;
        if &take::<8>(&mut s)? != b"NBDMAGIC" || &take::<8>(&mut s)? != b"IHAVEOPT" {
            return Err(bad("not an NBD server"));
        }
        let no_zeroes = u16::from_be_bytes(take(&mut s)?) & 2 != 0;
        let mut hello = (1u32 | if no_zeroes { 2 } else { 0 }).to_be_bytes().to_vec();
        hello.extend(b"IHAVEOPT");
        hello.extend(1u32.to_be_bytes()); // NBD_OPT_EXPORT_NAME
        hello.extend((export.len() as u32).to_be_bytes());
        hello.extend(export.as_bytes());
        s.write_all(&hello)?;
        let size = u64::from_be_bytes(take(&mut s)?);
        take::<2>(&mut s)?; // flags of the export
        if !no_zeroes {
            take::<124>(&mut s)?;
        }
        Ok(Nbd {
            stream: s,
            size,
            handle: 0,
        })
    }

    fn request(&mut self, command: u16, off: u64, len: u32) -> io::Result<()> {
        self.handle += 1;
        let mut r = REQUEST.to_be_bytes().to_vec();
        r.extend(0u16.to_be_bytes());
        r.extend(command.to_be_bytes());
        r.extend(self.handle.to_be_bytes());
        r.extend(off.to_be_bytes());
        r.extend(len.to_be_bytes());
        self.stream.write_all(&r)
    }
}

impl ReadAt for Nbd {
    fn read_at(&mut self, off: u64, buf: &mut [u8]) -> io::Result<()> {
        if off.checked_add(buf.len() as u64).is_none_or(|end| end > self.size) {
            return Err(io::Error::new(
                io::ErrorKind::UnexpectedEof,
                "read beyond the end of the disk",
            ));
        }
        let mut at = off;
        for part in buf.chunks_mut(MAX_READ) {
            self.request(READ, at, part.len() as u32)?;
            let reply = take::<16>(&mut self.stream)?;
            let field = |i: usize| u32::from_be_bytes([reply[i], reply[i + 1], reply[i + 2], reply[i + 3]]);
            if field(0) != REPLY {
                return Err(bad("bad NBD reply"));
            }
            if field(4) != 0 {
                return Err(io::Error::other(format!("NBD read error {}", field(4))));
            }
            self.stream.read_exact(part)?;
            at += part.len() as u64;
        }
        Ok(())
    }
}

impl Drop for Nbd {
    fn drop(&mut self) {
        let _ = self.request(DISCONNECT, 0, 0); // the server may be gone already
    }
}

/// `[start, start + len)` of a disk as a volume that begins at 0; never reads a neighbouring partition.
pub struct Window<D> {
    pub disk: D,
    pub start: u64,
    pub len: u64,
}

impl<D: ReadAt> ReadAt for Window<D> {
    fn read_at(&mut self, off: u64, buf: &mut [u8]) -> io::Result<()> {
        if off.checked_add(buf.len() as u64).is_none_or(|end| end > self.len) {
            return Err(io::Error::new(
                io::ErrorKind::UnexpectedEof,
                "read beyond the end of the partition",
            ));
        }
        self.disk.read_at(self.start + off, buf)
    }
}

fn u32_at(b: &[u8], o: usize) -> u32 {
    b.get(o..o + 4)
        .map_or(0, |s| u32::from_le_bytes([s[0], s[1], s[2], s[3]]))
}

fn u64_at(b: &[u8], o: usize) -> u64 {
    u32_at(b, o) as u64 | (u32_at(b, o + 4) as u64) << 32
}

/// (start, length) in bytes of every NTFS partition: GPT, primary MBR partitions, or the whole disk.
pub fn ntfs_partitions(disk: &mut dyn ReadAt) -> io::Result<Vec<(u64, u64)>> {
    let mut first = [0u8; 2 * SECTOR as usize];
    disk.read_at(0, &mut first)?;
    if &first[3..11] == b"NTFS    " {
        return Ok(vec![(0, u64_at(&first, 0x28).saturating_mul(SECTOR))]);
    }
    let mut found = Vec::new();
    let header = &first[SECTOR as usize..];
    if header.starts_with(b"EFI PART") {
        let (table, count, size) = (u64_at(header, 72), u32_at(header, 80), u32_at(header, 84));
        if count > MAX_PARTITIONS || !(128..=4096).contains(&size) {
            return Err(bad("implausible GPT header"));
        }
        let mut entries = vec![0u8; (count * size) as usize];
        disk.read_at(table.saturating_mul(SECTOR), &mut entries)?;
        for e in entries.chunks_exact(size as usize).filter(|e| e[..16] != [0u8; 16]) {
            let (from, to) = (u64_at(e, 32), u64_at(e, 40));
            if to >= from && to < u64::MAX / SECTOR {
                found.push((from * SECTOR, (to - from + 1) * SECTOR));
            }
        }
    } else if first[510..512] == [0x55, 0xAA] {
        for e in first[0x1BE..0x1FE].chunks_exact(16).filter(|e| e[4] != 0) {
            found.push((u32_at(e, 8) as u64 * SECTOR, u32_at(e, 12) as u64 * SECTOR));
        }
    }
    let mut ntfs = Vec::new();
    for (start, len) in found {
        let mut boot = [0u8; 11];
        if disk.read_at(start, &mut boot).is_ok() && &boot[3..] == b"NTFS    " {
            ntfs.push((start, len));
        }
    }
    Ok(ntfs)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ntfs::volume::MemVolume;

    fn disk(gpt: bool) -> MemVolume {
        let mut d = vec![0u8; 64 * 512];
        d[510..512].copy_from_slice(&[0x55, 0xAA]);
        let (table, start) = if gpt { (2 * 512, 32) } else { (0x1BE, 8) };
        if gpt {
            d[512..520].copy_from_slice(b"EFI PART");
            d[512 + 72] = 2;
            d[512 + 80] = 4;
            d[512 + 84] = 128;
        }
        for (i, (from, len)) in [(40u8, 4u8), (50, 6)].into_iter().enumerate() {
            let e = table + i * if gpt { 128 } else { 16 };
            d[e + 4] = 7;
            d[e + start] = from;
            d[e + if gpt { 40 } else { 12 }] = if gpt { from + len - 1 } else { len };
        }
        d[50 * 512 + 3..50 * 512 + 11].copy_from_slice(b"NTFS    ");
        MemVolume(d)
    }

    #[test]
    fn finds_the_ntfs_partition() {
        for gpt in [true, false] {
            assert_eq!(ntfs_partitions(&mut disk(gpt)).unwrap(), [(50 * 512, 6 * 512)]);
        }
        assert!(ntfs_partitions(&mut MemVolume(vec![0; 1024])).unwrap().is_empty());
    }

    #[test]
    fn a_window_ends_at_its_partition() {
        let mut w = Window {
            disk: MemVolume((0..100).collect()),
            start: 10,
            len: 20,
        };
        let mut b = [0u8; 4];
        w.read_at(16, &mut b).unwrap();
        assert_eq!(b, [26, 27, 28, 29]);
        assert!(w.read_at(17, &mut b).is_err());
        assert!(w.read_at(u64::MAX, &mut b).is_err());
    }
}
