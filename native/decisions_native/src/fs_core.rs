//! GIL-free deterministic repository file walker for `project_scan.py`.
//!
//! Uses `DirEntry::file_type()` (`d_type` from `getdirentries`) to avoid
//! per-file `lstat()` syscalls and Python `Path` object churn while matching
//! `_source_files` / `_iter_files` / `_iter_suffix` ordering and pruning rules.

use std::collections::HashSet;
use std::fs;
use std::path::{Path, PathBuf};

fn matches_prefix(rel_parts: &[String], prefixes: &[Vec<String>]) -> bool {
    for prefix in prefixes {
        if !prefix.is_empty()
            && rel_parts.len() >= prefix.len()
            && rel_parts[..prefix.len()] == prefix[..]
        {
            return true;
        }
    }
    false
}

pub fn walk_source_files(
    root: &str,
    skip_dirs: &[String],
    skip_rel_prefixes: &[Vec<String>],
    vendor_marker: &str,
    names: Option<&[String]>,
    suffixes: Option<&[String]>,
    limit: usize,
) -> Vec<String> {
    let root_path = PathBuf::from(root);
    if !root_path.is_dir() {
        return Vec::new();
    }

    let skip_set: HashSet<&str> = skip_dirs.iter().map(|s| s.as_str()).collect();
    let name_set: Option<HashSet<&str>> =
        names.map(|list| list.iter().map(|s| s.as_str()).collect());
    let suffix_set: Option<HashSet<String>> =
        suffixes.map(|list| list.iter().map(|s| s.to_ascii_lowercase()).collect());

    let mut out: Vec<String> = Vec::new();
    // Explicit stack for deterministic pre-order traversal matching os.walk(sorted).
    let mut stack: Vec<(PathBuf, Vec<String>)> = vec![(root_path, Vec::new())];

    while let Some((dir_path, rel_parts)) = stack.pop() {
        let read_dir = match fs::read_dir(&dir_path) {
            Ok(rd) => rd,
            Err(_) => continue,
        };

        let mut subdirs: Vec<(String, PathBuf)> = Vec::new();
        let mut files: Vec<(String, PathBuf)> = Vec::new();

        for entry_res in read_dir {
            let entry = match entry_res {
                Ok(e) => e,
                Err(_) => continue,
            };
            let os_name = entry.file_name();
            let name = match os_name.to_str() {
                Some(s) => s,
                None => continue,
            };
            if name.starts_with('.') {
                continue;
            }
            let ft = match entry.file_type() {
                Ok(t) => t,
                Err(_) => continue,
            };
            if ft.is_symlink() {
                continue;
            }
            if ft.is_dir() {
                if skip_set.contains(name) || name.ends_with(".app") {
                    continue;
                }
                let child_path = entry.path();
                let mut child_rel = rel_parts.clone();
                child_rel.push(name.to_owned());
                if matches_prefix(&child_rel, skip_rel_prefixes) {
                    continue;
                }
                if !vendor_marker.is_empty() && child_path.join(vendor_marker).is_file() {
                    continue;
                }
                subdirs.push((name.to_owned(), child_path));
            } else if ft.is_file() {
                files.push((name.to_owned(), entry.path()));
            }
        }

        files.sort_unstable_by(|a, b| a.0.cmp(&b.0));
        for (fname, fpath) in files {
            if let Some(ref allowed_names) = name_set {
                if !allowed_names.contains(fname.as_str()) {
                    continue;
                }
            }
            if let Some(ref allowed_suffixes) = suffix_set {
                let ext = Path::new(&fname)
                    .extension()
                    .and_then(|e| e.to_str())
                    .map(|e| format!(".{}", e.to_ascii_lowercase()))
                    .unwrap_or_default();
                if !allowed_suffixes.contains(&ext) {
                    continue;
                }
            }
            if let Some(s) = fpath.to_str() {
                out.push(s.to_owned());
                if limit > 0 && out.len() >= limit {
                    return out;
                }
            }
        }

        subdirs.sort_unstable_by(|a, b| a.0.cmp(&b.0));
        // Push in reverse so pop() visits subdirs in ascending lexical order.
        for (dname, dpath) in subdirs.into_iter().rev() {
            let mut child_rel = rel_parts.clone();
            child_rel.push(dname);
            stack.push((dpath, child_rel));
        }
    }

    out
}
