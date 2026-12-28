# adare-ntfs

Reads files of a Windows guest from the disk image of a stopped VM. ADARE's host-side backend
(`--backend hostside`) uses it for Windows; nothing else needs it, so `make install` does not build it.

    uv pip install ./adare-ntfs        # needs a Rust toolchain (rustup or your package manager)

It opens a raw image, or any image `qemu-nbd` can serve (qcow2 with backing files), and never writes.

    import adare_ntfs
    volume = adare_ntfs.open_nbd('/tmp/disk.sock', 'disk')[0]
    volume.stat('/Users/adare/a.txt').modified
    volume.extract('/Users/adare/a.txt', 'a.txt')
    volume.walk()                      # every file and directory from the file table

Handled: resident and fragmented files, named streams, sparse files, NTFS compression, "compact" system files
(XPRESS), junctions and symbolic links. A file it cannot return exactly (encrypted, LZX, deduplicated, not
downloaded from the cloud) raises `NtfsError`; it never returns zeros or raw data instead.

Limits: the file system journal is not replayed, so shut the guest down cleanly first. Only drive `C:` style
volume paths (`/Users/...`) exist here; the caller maps drive letters.

The parsers (`src/ntfs`) come from the qfm-disk crate of the qemufile project (MIT OR Apache-2.0), without its
model of the running disk. `compress.rs` and `links.rs` are new here.

    cargo test                         # parsers and test images
    maturin develop --release          # into the active virtual environment
