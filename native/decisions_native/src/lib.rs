//! `decisions_native`: GIL-free Rust + PyO3 in-process engine for DecisionsAI (Phase 4 / WS-6).

pub mod audio_core;
pub mod fs_core;
pub mod index_core;
pub mod stream_core;

use pyo3::prelude::*;
use pyo3::types::PyBytes;

use crate::stream_core::ClauseChunkerCore;

#[pyfunction]
fn rms_dbfs_pcm16(py: Python<'_>, pcm: &[u8]) -> f64 {
    py.allow_threads(|| audio_core::rms_dbfs_pcm16(pcm))
}

#[pyfunction]
fn resample_linear_f32_step(
    py: Python<'_>,
    carry: Vec<f32>,
    chunk: Vec<f32>,
    source_rate: u32,
    target_rate: u32,
    phase: f64,
) -> (Vec<f32>, Vec<f32>, f64) {
    py.allow_threads(|| {
        audio_core::resample_linear_f32_step(&carry, &chunk, source_rate, target_rate, phase)
    })
}

#[pyfunction]
fn ring_buffer_pull_f32(
    py: Python<'_>,
    buf: Vec<f32>,
    write_pos: usize,
    num_samples: usize,
    delay_samples: usize,
) -> Vec<f32> {
    py.allow_threads(|| audio_core::ring_buffer_pull_f32(&buf, write_pos, num_samples, delay_samples))
}

#[pyfunction]
fn apply_fade_out_pcm16<'py>(
    py: Python<'py>,
    pcm: &[u8],
    fade_ms: f32,
    sample_rate: u32,
) -> Bound<'py, PyBytes> {
    let out = py.allow_threads(|| audio_core::apply_fade_out_pcm16(pcm, fade_ms, sample_rate));
    PyBytes::new(py, &out)
}

#[pyfunction]
fn top_k_cosine_f32(
    py: Python<'_>,
    matrix_bytes: &[u8],
    rows: usize,
    dim: usize,
    query_bytes: &[u8],
    k: usize,
) -> Vec<(usize, f32)> {
    py.allow_threads(|| index_core::top_k_cosine_f32(matrix_bytes, rows, dim, query_bytes, k))
}

#[pyfunction]
fn bm25_top_k(py: Python<'_>, docs: Vec<String>, query: &str, k: usize) -> Vec<(usize, f32)> {
    py.allow_threads(|| index_core::bm25_top_k(&docs, query, k))
}

#[pyfunction]
fn scrub_literals_fast(
    py: Python<'_>,
    text: &str,
    literals: Vec<String>,
    replacement: &str,
) -> String {
    py.allow_threads(|| index_core::scrub_literals_fast(text, &literals, replacement))
}

#[pyfunction]
fn scrub_url_credentials_fast(py: Python<'_>, text: &str) -> String {
    py.allow_threads(|| index_core::scrub_url_credentials_fast(text))
}

#[pyfunction]
fn gray_diff_mean(py: Python<'_>, a: &[u8], b: &[u8]) -> f64 {
    py.allow_threads(|| stream_core::gray_diff_mean(a, b))
}

#[pyfunction]
fn gray_diff_bbox(
    py: Python<'_>,
    a: &[u8],
    b: &[u8],
    width: usize,
    height: usize,
    cutoff: u8,
) -> Option<(usize, usize, usize, usize)> {
    py.allow_threads(|| stream_core::gray_diff_bbox(a, b, width, height, cutoff))
}

#[pyfunction]
fn patch_mean_abs_diff_rgb(
    py: Python<'_>,
    a: &[u8],
    b: &[u8],
    width: usize,
    height: usize,
    x0: usize,
    y0: usize,
    x1: usize,
    y1: usize,
) -> f64 {
    py.allow_threads(|| stream_core::patch_mean_abs_diff_rgb(a, b, width, height, x0, y0, x1, y1))
}

#[pyfunction]
fn detect_local_pane_scroll_rgb(
    py: Python<'_>,
    a: &[u8],
    b: &[u8],
    width: usize,
    height: usize,
    cx: usize,
    cy: usize,
    dy: i32,
) -> (bool, bool, i32, f64) {
    py.allow_threads(|| stream_core::detect_local_pane_scroll_rgb(a, b, width, height, cx, cy, dy))
}

#[pyfunction]
fn normalize_stream_dashes(py: Python<'_>, text: &str) -> String {
    py.allow_threads(|| stream_core::normalize_stream_dashes(text))
}

#[pyfunction]
#[pyo3(signature = (root, skip_dirs, skip_rel_prefixes, vendor_marker=".decisions-vendor.json", names=None, suffixes=None, limit=0))]
fn walk_source_files(
    py: Python<'_>,
    root: &str,
    skip_dirs: Vec<String>,
    skip_rel_prefixes: Vec<Vec<String>>,
    vendor_marker: &str,
    names: Option<Vec<String>>,
    suffixes: Option<Vec<String>>,
    limit: usize,
) -> Vec<String> {
    py.allow_threads(|| {
        fs_core::walk_source_files(
            root,
            &skip_dirs,
            &skip_rel_prefixes,
            vendor_marker,
            names.as_deref(),
            suffixes.as_deref(),
            limit,
        )
    })
}

#[pyclass]
struct ClauseChunker {
    inner: ClauseChunkerCore,
}

#[pymethods]
impl ClauseChunker {
    #[new]
    #[pyo3(signature = (min_words=6, soft_words=9, max_words=18))]
    fn new(min_words: usize, soft_words: usize, max_words: usize) -> Self {
        Self {
            inner: ClauseChunkerCore::new(min_words, soft_words, max_words),
        }
    }

    fn push(&mut self, delta: &str) -> Vec<String> {
        self.inner.push(delta)
    }

    fn flush(&mut self) -> Option<String> {
        self.inner.flush()
    }

    fn reset(&mut self) {
        self.inner.reset();
    }
}

#[pymodule]
fn decisions_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    // audio_core
    m.add_function(wrap_pyfunction!(rms_dbfs_pcm16, m)?)?;
    m.add_function(wrap_pyfunction!(resample_linear_f32_step, m)?)?;
    m.add_function(wrap_pyfunction!(ring_buffer_pull_f32, m)?)?;
    m.add_function(wrap_pyfunction!(apply_fade_out_pcm16, m)?)?;
    // index_core
    m.add_function(wrap_pyfunction!(top_k_cosine_f32, m)?)?;
    m.add_function(wrap_pyfunction!(bm25_top_k, m)?)?;
    m.add_function(wrap_pyfunction!(scrub_literals_fast, m)?)?;
    m.add_function(wrap_pyfunction!(scrub_url_credentials_fast, m)?)?;
    // stream_core
    m.add_function(wrap_pyfunction!(gray_diff_mean, m)?)?;
    m.add_function(wrap_pyfunction!(gray_diff_bbox, m)?)?;
    m.add_function(wrap_pyfunction!(patch_mean_abs_diff_rgb, m)?)?;
    m.add_function(wrap_pyfunction!(detect_local_pane_scroll_rgb, m)?)?;
    m.add_function(wrap_pyfunction!(normalize_stream_dashes, m)?)?;
    // fs_core
    m.add_function(wrap_pyfunction!(walk_source_files, m)?)?;
    m.add_class::<ClauseChunker>()?;
    Ok(())
}
