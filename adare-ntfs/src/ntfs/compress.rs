//! Decompression of file content: NTFS compression (LZNT1) and the XPRESS chunks of files that Windows
//! keeps "compact" (WOF). Pure functions over bytes from an untrusted disk: every access is checked.

use super::{le16, le32, Error, Result};

const LZNT1_CHUNK: usize = 4096;

/// Decompress the clusters of one compression unit into `out` (its uncompressed size). What the data
/// does not cover stays zero, as Windows reads it.
pub fn lznt1(src: &[u8], out: &mut [u8]) -> Result<()> {
    out.fill(0);
    let (mut i, mut chunk) = (0usize, 0usize);
    while i + 2 <= src.len() && chunk < out.len() {
        let header = le16(src, i);
        if header == 0 {
            break;
        }
        let end = i + 2 + (header & 0x0FFF) as usize + 1;
        let body = src
            .get(i + 2..end)
            .ok_or(Error::Corrupt("LZNT1 chunk longer than its unit"))?;
        let limit = (chunk + LZNT1_CHUNK).min(out.len());
        let dst = &mut out[chunk..limit];
        if header & 0x8000 == 0 {
            let n = body.len().min(dst.len());
            dst[..n].copy_from_slice(&body[..n]);
        } else {
            lznt1_chunk(body, dst)?;
        }
        i = end;
        chunk += LZNT1_CHUNK;
    }
    Ok(())
}

fn lznt1_chunk(src: &[u8], dst: &mut [u8]) -> Result<()> {
    let (mut i, mut o) = (0usize, 0usize);
    while i < src.len() {
        let flags = src[i];
        i += 1;
        for bit in 0..8 {
            if i >= src.len() || o >= dst.len() {
                return Ok(());
            }
            if flags & (1 << bit) == 0 {
                dst[o] = src[i];
                i += 1;
                o += 1;
                continue;
            }
            if i + 2 > src.len() || o == 0 {
                return Err(Error::Corrupt("LZNT1 back reference"));
            }
            let token = le16(src, i) as usize;
            i += 2;
            // The further into the chunk, the more bits the distance has and the fewer the length.
            let mut len_bits = 12;
            let mut reach = (o - 1) >> 4;
            while reach > 0 {
                len_bits -= 1;
                reach >>= 1;
            }
            let distance = (token >> len_bits) + 1;
            let len = (token & ((1 << len_bits) - 1)) + 3;
            if distance > o {
                return Err(Error::Corrupt("LZNT1 back reference before the chunk"));
            }
            for _ in 0..len.min(dst.len() - o) {
                dst[o] = dst[o - distance];
                o += 1;
            }
        }
    }
    Ok(())
}

/// How a compact file is stored: from the value of its reparse point.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Compact {
    pub chunk: u64,
}

/// The chunk size of a WOF reparse point; `Unsupported` for LZX and for files kept in a WIM image.
pub fn compact_info(reparse: &[u8]) -> Result<Compact> {
    let (provider, algorithm) = (le32(reparse, 12), le32(reparse, 20));
    if reparse.len() < 24 || provider != 2 {
        return Err(Error::Unsupported("wof (content in another file)"));
    }
    match algorithm {
        0 => Ok(Compact { chunk: 4 << 10 }),
        2 => Ok(Compact { chunk: 8 << 10 }),
        3 => Ok(Compact { chunk: 16 << 10 }),
        _ => Err(Error::Unsupported("wof (LZX)")),
    }
}

const SYMBOLS: usize = 512;
const TABLE_BITS: usize = 15;

/// Reads the bit stream of XPRESS Huffman: 16-bit little-endian words, most significant bit first,
/// with single bytes taken from between the words.
struct Bits<'a> {
    src: &'a [u8],
    pos: usize,
    word: u32,
    /// Valid bits of `word` beyond the 16 that are always kept.
    extra: i32,
}

impl Bits<'_> {
    fn new(src: &[u8], pos: usize) -> Bits<'_> {
        let word = (le16(src, pos) as u32) << 16 | le16(src, pos + 2) as u32;
        Bits {
            src,
            pos: pos + 4,
            word,
            extra: 16,
        }
    }

    fn skip(&mut self, n: u32) {
        self.word = self.word.checked_shl(n).unwrap_or(0);
        self.extra -= n as i32;
        if self.extra < 0 {
            self.word |= (le16(self.src, self.pos) as u32) << -self.extra;
            self.pos += 2;
            self.extra += 16;
        }
    }

    fn byte(&mut self) -> Result<usize> {
        let b = *self.src.get(self.pos).ok_or(Error::Corrupt("XPRESS data ends early"))?;
        self.pos += 1;
        Ok(b as usize)
    }
}

/// Decompress one XPRESS Huffman chunk (at most 64 KiB) into `out`, which it must fill.
pub fn xpress_huffman(src: &[u8], out: &mut [u8]) -> Result<()> {
    let lengths = src
        .get(..SYMBOLS / 2)
        .ok_or(Error::Corrupt("XPRESS chunk without its table"))?;
    let table = huffman_table(lengths)?;
    let mut bits = Bits::new(src, SYMBOLS / 2);
    let mut o = 0usize;
    while o < out.len() {
        if bits.pos > src.len() + 8 {
            return Err(Error::Corrupt("XPRESS data ends early"));
        }
        let (symbol, len) = table[(bits.word >> (32 - TABLE_BITS)) as usize];
        bits.skip(len as u32);
        if symbol < 256 {
            out[o] = symbol as u8;
            o += 1;
            continue;
        }
        let symbol = symbol as usize - 256;
        let mut count = symbol & 15;
        if count == 15 {
            count = bits.byte()?;
            if count == 255 {
                count = le16(src, bits.pos) as usize;
                bits.pos += 2;
                if count == 0 {
                    count = le32(src, bits.pos) as usize;
                    bits.pos += 4;
                }
                count = count.checked_sub(15).ok_or(Error::Corrupt("XPRESS match length"))?;
            }
            count += 15;
        }
        count += 3;
        let offset_bits = (symbol >> 4) as u32;
        let low = if offset_bits == 0 {
            0
        } else {
            bits.word >> (32 - offset_bits)
        };
        bits.skip(offset_bits);
        let distance = low as usize + (1usize << offset_bits);
        if distance > o {
            return Err(Error::Corrupt("XPRESS back reference before the chunk"));
        }
        for _ in 0..count.min(out.len() - o) {
            out[o] = out[o - distance];
            o += 1;
        }
    }
    Ok(())
}

/// (symbol, code length) for every 15-bit prefix of the canonical code with these 4-bit lengths.
fn huffman_table(lengths: &[u8]) -> Result<Vec<(u16, u8)>> {
    let length = |symbol: usize| (lengths[symbol / 2] >> (4 * (symbol % 2))) & 15;
    let mut table = Vec::with_capacity(1 << TABLE_BITS);
    for len in 1..=TABLE_BITS as u8 {
        for symbol in (0..SYMBOLS).filter(|&s| length(s) == len) {
            let codes = 1usize << (TABLE_BITS - len as usize);
            if table.len() + codes > 1 << TABLE_BITS {
                return Err(Error::Corrupt("XPRESS code table is over-full"));
            }
            table.extend(std::iter::repeat_n((symbol as u16, len), codes));
        }
    }
    if table.len() != 1 << TABLE_BITS {
        return Err(Error::Corrupt("XPRESS code table has gaps"));
    }
    Ok(table)
}

#[cfg(test)]
mod tests {
    use super::super::testutil::Rng;
    use super::*;

    #[test]
    fn lznt1_example_of_the_specification() {
        // [MS-XCA] 3.1: "F# F# G A A G F# E D D E F# F# E E F# F# G A A G F# E D D E F# E D D E E ..."
        let compressed = [
            0x38, 0xb0, 0x88, 0x46, 0x23, 0x20, 0x00, 0x20, 0x47, 0x20, 0x41, 0x00, 0x10, 0xa2, 0x47, 0x01, 0xa0, 0x45,
            0x20, 0x44, 0x00, 0x08, 0x45, 0x01, 0x50, 0x79, 0x00, 0xc0, 0x45, 0x20, 0x05, 0x24, 0x13, 0x88, 0x05, 0xb4,
            0x02, 0x4a, 0x44, 0xef, 0x03, 0x58, 0x02, 0x8c, 0x09, 0x16, 0x01, 0x48, 0x45, 0x00, 0xbe, 0x00, 0x9e, 0x00,
            0x04, 0x01, 0x18, 0x90, 0x00,
        ];
        let plain = b"F# F# G A A G F# E D D E F# F# E E F# F# G A A G F# E D D E F# E D D E E F# D E F# G F# D E F# G F# E D E A F# F# G A A G F# E D D E F# E D D\0";
        let mut out = vec![0u8; plain.len()];
        lznt1(&compressed, &mut out).unwrap();
        assert_eq!(out, plain);
    }

    #[test]
    fn xpress_example_of_the_specification() {
        // [MS-XCA] 3.2: 26 literals, code lengths 4 and 5
        let mut src = vec![0u8; 256];
        src[0x30..0x40].copy_from_slice(&[
            0x50, 0x55, 0x55, 0x55, 0x55, 0x55, 0x55, 0x55, 0x55, 0x55, 0x55, 0x45, 0x44, 0x04, 0, 0,
        ]);
        src[0x80] = 0x04;
        src.extend([
            0xd8, 0x52, 0x3e, 0xd7, 0x94, 0x11, 0x5b, 0xe9, 0x19, 0x5f, 0xf9, 0xd6, 0x7c, 0xdf, 0x8d, 0x04, 0, 0, 0, 0,
        ]);
        let mut out = vec![0u8; 26];
        xpress_huffman(&src, &mut out).unwrap();
        assert_eq!(out, b"abcdefghijklmnopqrstuvwxyz");
    }

    #[test]
    fn garbage_never_panics() {
        let mut rng = Rng(0x1357_9bdf_0246_8ace);
        let mut out = vec![0u8; 8192];
        for round in 0..3000 {
            let mut b: Vec<u8> = (0..rng.below(900)).map(|_| rng.next() as u8).collect();
            if round % 2 == 0 && b.len() > 256 {
                b[..256].fill(0x99); // a full table: 512 codes of 9 bits
            }
            let _ = lznt1(&b, &mut out);
            let _ = xpress_huffman(&b, &mut out);
            let _ = compact_info(&b);
        }
    }
}
