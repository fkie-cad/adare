//! Path resolution through junctions and symbolic links (`C:\Documents and Settings` -> `C:\Users`).

use super::attr::{TAG_MOUNT_POINT, TAG_SYMLINK, T_REPARSE_POINT};
use super::volume::{Volume, ROOT_RECORD};
use super::{le16, le32, utf16_lossy, Error, Result};

const MAX_LINKS: usize = 40;
const SYMLINK_FLAG_RELATIVE: u32 = 1;

/// Target of a junction or symbolic link with `/` separators: absolute (`/Users`, without the drive)
/// or relative (`../x`). `None` for any other reparse point; `Unsupported` for a target on another volume.
pub fn link_target(reparse: &[u8]) -> Result<Option<String>> {
    let tag = le32(reparse, 0);
    let names = match tag {
        TAG_SYMLINK => 20,
        TAG_MOUNT_POINT => 16,
        _ => return Ok(None),
    };
    let start = names + le16(reparse, 8) as usize;
    let raw = reparse
        .get(start..start + le16(reparse, 10) as usize)
        .ok_or(Error::Corrupt("link target"))?;
    let text = utf16_lossy(raw).replace('\\', "/");
    if tag == TAG_SYMLINK && le32(reparse, 16) & SYMLINK_FLAG_RELATIVE != 0 {
        return Ok(Some(text));
    }
    let path = text.strip_prefix("/??/").unwrap_or(&text);
    match path.as_bytes() {
        [b'C' | b'c', b':', rest @ ..] if rest.is_empty() || rest[0] == b'/' => {
            Ok(Some(format!("/{}", path[2..].trim_start_matches('/'))))
        }
        _ => Err(Error::Unsupported("link to another volume")),
    }
}

impl Volume {
    /// Target of the link that record `n` is, if it is one.
    pub fn link_of(&mut self, n: u64) -> Result<Option<String>> {
        let attrs = self.attrs_of(n)?;
        match attrs
            .iter()
            .find(|a| a.type_code == T_REPARSE_POINT)
            .and_then(|a| a.resident())
        {
            Some(value) => link_target(value),
            None => Ok(None),
        }
    }

    /// Record of `path`, following links in its directories and, if `follow`, a link at its end.
    pub fn resolve_links(&mut self, path: &str, follow: bool) -> Result<u64> {
        let split = |p: &str| {
            p.split('/')
                .filter(|c| !c.is_empty() && *c != ".")
                .rev()
                .map(str::to_string)
                .collect::<Vec<_>>()
        };
        let missing = || Error::NotFound(path.to_string());
        let mut todo = split(path); // last component first
        let mut trail = vec![ROOT_RECORD];
        let mut links = 0;
        while let Some(name) = todo.pop() {
            if name == ".." {
                if trail.len() > 1 {
                    trail.pop();
                }
                continue;
            }
            let dir = *trail.last().unwrap_or(&ROOT_RECORD);
            if !self.read_record(dir)?.is_dir() {
                return Err(missing());
            }
            let child = self.lookup(dir, &name, path)?.ok_or_else(missing)?.record;
            let target = if follow || !todo.is_empty() {
                self.link_of(child)?
            } else {
                None
            };
            let Some(target) = target else {
                trail.push(child);
                continue;
            };
            links += 1;
            if links > MAX_LINKS {
                return Err(Error::Corrupt("too many links"));
            }
            if target.starts_with('/') {
                trail.truncate(1);
            }
            todo.extend(split(&target));
        }
        Ok(*trail.last().unwrap_or(&ROOT_RECORD))
    }
}

#[cfg(test)]
mod tests {
    use super::super::testutil::utf16;
    use super::*;

    fn reparse(tag: u32, flags: Option<u32>, target: &str) -> Vec<u8> {
        let name = utf16(target);
        let mut v = tag.to_le_bytes().to_vec();
        v.extend([0u8; 4]);
        v.extend(0u16.to_le_bytes());
        v.extend((name.len() as u16).to_le_bytes());
        v.extend([0u8; 4]);
        v.extend(flags.map(|f| f.to_le_bytes().to_vec()).unwrap_or_default());
        v.extend(name);
        v
    }

    #[test]
    fn targets() {
        let junction = |t| link_target(&reparse(TAG_MOUNT_POINT, None, t));
        assert_eq!(junction(r"\??\C:\Users").unwrap().unwrap(), "/Users");
        assert_eq!(junction(r"\??\C:\").unwrap().unwrap(), "/");
        assert!(junction(r"\??\D:\x").is_err());
        assert!(junction(r"\??\Volume{1}\").is_err());
        assert_eq!(
            link_target(&reparse(TAG_SYMLINK, Some(1), r"..\Public"))
                .unwrap()
                .unwrap(),
            "../Public"
        );
        assert_eq!(
            link_target(&reparse(TAG_SYMLINK, Some(0), r"\??\C:\ProgramData"))
                .unwrap()
                .unwrap(),
            "/ProgramData"
        );
        assert_eq!(link_target(&reparse(0x8000_0017, None, "x")).unwrap(), None);
        assert!(link_target(&reparse(TAG_SYMLINK, Some(1), "abc")[..22]).is_err());
    }
}
