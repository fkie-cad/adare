//! Read-only NTFS access to the disk image of a stopped VM. See README.md.
#[cfg(unix)]
pub mod disk;
pub mod ntfs;

#[cfg(all(feature = "python", unix))]
mod py;
