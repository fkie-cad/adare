//! The Python module `adare_ntfs`. Long calls release the GIL; an error, and as a last resort a panic,
//! becomes a Python exception.

use crate::disk::{ntfs_partitions, Nbd, Window};
use crate::ntfs::attr::StandardInfo;
use crate::ntfs::volume::{FileInfo, ReadAt};
use crate::ntfs::{self, Error};
use pyo3::create_exception;
use pyo3::exceptions::{PyFileNotFoundError, PyOSError, PyRuntimeError};
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::path::PathBuf;
use std::sync::Mutex;

create_exception!(
    adare_ntfs,
    NtfsError,
    PyRuntimeError,
    "The volume is damaged, or the file is stored in a way this module cannot read."
);

fn to_py(e: Error) -> PyErr {
    match e {
        Error::NotFound(path) => PyFileNotFoundError::new_err(path),
        Error::Io(text) => PyOSError::new_err(text),
        other => NtfsError::new_err(other.to_string()),
    }
}

fn run<T: Send>(py: Python<'_>, f: impl FnOnce() -> ntfs::Result<T> + Send) -> PyResult<T> {
    match py.detach(|| catch_unwind(AssertUnwindSafe(f))) {
        Ok(result) => result.map_err(to_py),
        Err(_) => Err(NtfsError::new_err("internal error while reading the volume")),
    }
}

/// Metadata of a file or directory. Times are seconds since 1970 (UTC).
#[pyclass(frozen, get_all, module = "adare_ntfs", skip_from_py_object)]
#[derive(Clone)]
struct Entry {
    path: String,
    record: u64,
    is_dir: bool,
    size: u64,
    attributes: u32,
    created: f64,
    modified: f64,
    changed: f64,
    accessed: f64,
    link_target: Option<String>,
    streams: Vec<(String, u64)>,
    /// how the content is stored: "compressed", "encrypted", "sparse", "wof", "cloud", ...
    flags: Vec<String>,
}

const TICKS: f64 = 1e7;
const EPOCH: f64 = 11_644_473_600.0; // 1601 to 1970

impl Entry {
    fn new(path: String, info: &FileInfo, link_target: Option<String>) -> Entry {
        let none = StandardInfo {
            created: 0,
            modified: 0,
            mft_modified: 0,
            accessed: 0,
            attrs: 0,
            security_id: None,
            usn: None,
        };
        let si = info.si.as_ref().unwrap_or(&none);
        let time = |t: u64| {
            if t == 0 {
                0.0
            } else {
                (t / 10_000_000) as f64 - EPOCH + (t % 10_000_000) as f64 / TICKS
            }
        };
        Entry {
            path,
            record: info.record,
            is_dir: info.is_dir,
            size: info.size,
            attributes: si.attrs,
            created: time(si.created),
            modified: time(si.modified),
            changed: time(si.mft_modified),
            accessed: time(si.accessed),
            link_target,
            streams: info.streams.clone(),
            flags: info.flags.iter().map(|f| f.to_string()).collect(),
        }
    }
}

#[pymethods]
impl Entry {
    fn __repr__(&self) -> String {
        format!(
            "Entry({:?}, {}, size={})",
            self.path,
            if self.is_dir { "dir" } else { "file" },
            self.size
        )
    }
}

/// One NTFS volume. Paths are `/`-separated from its root and not case-sensitive.
#[pyclass(frozen, module = "adare_ntfs")]
struct Volume {
    inner: Mutex<Option<ntfs::Volume>>,
}

impl Volume {
    fn with<T: Send>(
        &self,
        py: Python<'_>,
        f: impl FnOnce(&mut ntfs::Volume) -> ntfs::Result<T> + Send,
    ) -> PyResult<T> {
        run(py, || {
            let mut guard = self.inner.lock().unwrap_or_else(|p| p.into_inner());
            f(guard.as_mut().ok_or(Error::Io("the volume is closed".into()))?)
        })
    }
}

#[pymethods]
impl Volume {
    /// Metadata of `path`; a link at its end is followed unless `follow=False`.
    #[pyo3(signature = (path, follow=true))]
    fn stat(&self, py: Python<'_>, path: String, follow: bool) -> PyResult<Entry> {
        self.with(py, |v| {
            let n = v.resolve_links(&path, follow)?;
            let link = if follow { None } else { v.link_of(n).unwrap_or(None) };
            Ok(Entry::new(path, &v.info(n)?, link))
        })
    }

    /// Names in a directory, sorted.
    fn listdir(&self, py: Python<'_>, path: String) -> PyResult<Vec<String>> {
        self.with(py, |v| {
            let n = v.resolve_links(&path, true)?;
            if !v.read_record(n)?.is_dir() {
                return Err(Error::NotFound(format!("{path} is not a directory")));
            }
            let mut names: Vec<String> = v.list_dir(n)?.into_iter().map(|(name, _)| name).collect();
            names.sort();
            Ok(names)
        })
    }

    /// The content of a file, or of its named stream.
    #[pyo3(signature = (path, stream=String::new()))]
    fn read<'py>(&self, py: Python<'py>, path: String, stream: String) -> PyResult<Bound<'py, PyBytes>> {
        let data = self.with(py, |v| {
            let n = v.resolve_links(&path, true)?;
            v.read_data(n, &stream)
        })?;
        Ok(PyBytes::new(py, &data))
    }

    /// Copy a file to `dest` on this machine; returns its size.
    fn extract(&self, py: Python<'_>, path: String, dest: PathBuf) -> PyResult<u64> {
        self.with(py, |v| {
            let n = v.resolve_links(&path, true)?;
            let mut out = std::fs::File::create(&dest)?;
            v.read_data_to(n, "", &mut out)
        })
    }

    /// Every file and directory in use, one entry per name, straight from the file table.
    fn walk(&self, py: Python<'_>) -> PyResult<Vec<Entry>> {
        self.with(py, |v| {
            let infos = v.walk()?;
            let mut out = Vec::with_capacity(infos.len());
            for info in &infos {
                let link = if info.reparse_tag.is_some() {
                    v.link_of(info.record).unwrap_or(None)
                } else {
                    None
                };
                out.extend(info.paths.iter().map(|p| Entry::new(p.clone(), info, link.clone())));
            }
            Ok(out)
        })
    }

    /// Records the last `walk` could not read, as (record number, reason).
    fn walk_errors(&self, py: Python<'_>) -> PyResult<Vec<(u64, String)>> {
        self.with(py, |v| {
            Ok(v.walk_errors.iter().map(|(n, e)| (*n, e.to_string())).collect())
        })
    }

    /// Release the image; later calls raise OSError.
    fn close(&self, py: Python<'_>) {
        py.detach(|| drop(self.inner.lock().unwrap_or_else(|p| p.into_inner()).take()));
    }
}

fn volumes<D: ReadAt + 'static>(
    py: Python<'_>,
    open: impl Fn() -> std::io::Result<D> + Send + Sync,
) -> PyResult<Vec<Volume>> {
    run(py, || {
        // stays open until the volumes have their own connections: qemu-nbd ends with its last client
        let mut probe = open()?;
        let mut out = Vec::new();
        for (start, len) in ntfs_partitions(&mut probe)? {
            let volume = ntfs::Volume::open(Box::new(Window {
                disk: open()?,
                start,
                len,
            }))?;
            out.push(Volume {
                inner: Mutex::new(Some(volume)),
            });
        }
        Ok(out)
    })
}

/// The NTFS volumes of a raw disk image (or of a single partition).
#[pyfunction]
fn open_raw(py: Python<'_>, path: PathBuf) -> PyResult<Vec<Volume>> {
    volumes(py, || std::fs::File::open(&path))
}

/// The NTFS volumes of a disk served over NBD (`qemu-nbd --socket=... --export-name=...`).
#[pyfunction]
fn open_nbd(py: Python<'_>, socket: String, export: String) -> PyResult<Vec<Volume>> {
    volumes(py, || Nbd::connect(&socket, &export))
}

#[pymodule]
fn adare_ntfs(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("NtfsError", m.py().get_type::<NtfsError>())?;
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add_class::<Entry>()?;
    m.add_class::<Volume>()?;
    m.add_function(wrap_pyfunction!(open_raw, m)?)?;
    m.add_function(wrap_pyfunction!(open_nbd, m)?)?;
    Ok(())
}
