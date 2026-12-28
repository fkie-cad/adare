//! Images written by ntfs-3g; the expected values are those of The Sleuth Kit.
use adare_ntfs::ntfs::volume::{MemVolume, Volume};
use std::io::Read;

fn open(gz: &[u8]) -> Volume {
    let mut image = Vec::new();
    flate2::read::GzDecoder::new(gz).read_to_end(&mut image).unwrap();
    Volume::open(Box::new(MemVolume(image))).unwrap()
}

#[test]
fn a_compressed_file_reads_as_its_content() {
    let mut v = open(include_bytes!("images/compressed.img.gz"));
    let n = v.resolve_links("/C/c.BIN", true).unwrap();
    let data = v.read_data(n, "").unwrap();
    assert_eq!(data.len(), 262_144);
    assert!(v.info(n).unwrap().flags.contains(&"compressed"));
    // every 4 KiB block begins with a line that names the file and the block
    for (i, block) in data.chunks(4096).enumerate() {
        assert!(
            block.starts_with(format!("qfm:/c/c.bin:blk={i}:").as_bytes()),
            "block {i}"
        );
    }
    let mut streamed = Vec::new();
    assert_eq!(v.read_data_to(n, "", &mut streamed).unwrap(), 262_144);
    assert_eq!(streamed, data);
}

#[test]
fn named_streams_are_listed_and_read() {
    let mut v = open(include_bytes!("images/streams.img.gz"));
    let n = v.resolve_links("/host.txt", true).unwrap();
    let info = v.info(n).unwrap();
    assert!(info.streams.contains(&("big".to_string(), 32_768)));
    assert_eq!((info.size, v.read_data(n, "big").unwrap().len()), (200, 32_768));
    assert!(v.read_data(n, "none").is_err());
    assert!(v.resolve_links("/host.txt/x", true).is_err());
}
