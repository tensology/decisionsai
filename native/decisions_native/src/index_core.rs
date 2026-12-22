//! High-throughput vector cosine top-K, BM25 lexical search, and linear-time secret redaction.

use std::cmp::Ordering;
use std::collections::{HashMap, HashSet};

/// Compute top-K cosine similarity scores directly over contiguous little-endian f32 buffers.
/// Rows in `matrix_bytes` are expected to be unit-normalized (as produced by SBERT),
/// while `query_bytes` is normalized defensively if not already unit length.
pub fn top_k_cosine_f32(
    matrix_bytes: &[u8],
    rows: usize,
    dim: usize,
    query_bytes: &[u8],
    k: usize,
) -> Vec<(usize, f32)> {
    if rows == 0 || dim == 0 || k == 0 {
        return Vec::new();
    }
    let expected_mat = rows * dim * 4;
    let expected_q = dim * 4;
    if matrix_bytes.len() < expected_mat || query_bytes.len() < expected_q {
        return Vec::new();
    }

    let mut query = Vec::with_capacity(dim);
    let mut q_norm_sq = 0.0f32;
    for chunk in query_bytes[..expected_q].chunks_exact(4) {
        let v = f32::from_le_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]);
        q_norm_sq += v * v;
        query.push(v);
    }
    if q_norm_sq <= 1e-12 {
        return Vec::new();
    }
    let inv_norm = 1.0f32 / q_norm_sq.sqrt();
    if (inv_norm - 1.0).abs() > 1e-4 {
        for v in &mut query {
            *v *= inv_norm;
        }
    }

    let row_bytes = dim * 4;
    let mut scored: Vec<(usize, f32)> = Vec::with_capacity(rows);
    for r in 0..rows {
        let slice = &matrix_bytes[r * row_bytes..(r + 1) * row_bytes];
        let mut dot = 0.0f32;
        for (i, chunk) in slice.chunks_exact(4).enumerate() {
            let v = f32::from_le_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]);
            dot += v * query[i];
        }
        scored.push((r, dot));
    }

    let top_n = k.min(scored.len());
    scored.select_nth_unstable_by(top_n - 1, |a, b| {
        b.1.partial_cmp(&a.1).unwrap_or(Ordering::Equal)
    });
    scored.truncate(top_n);
    scored.sort_unstable_by(|a, b| b.1.partial_cmp(&a.1).unwrap_or(Ordering::Equal));
    scored
}

fn tokenize_ascii_lower(text: &str) -> Vec<String> {
    let mut tokens = Vec::new();
    let mut curr = String::new();
    for ch in text.chars() {
        if ch.is_alphanumeric() || ch == '_' {
            for lc in ch.to_lowercase() {
                curr.push(lc);
            }
        } else if !curr.is_empty() {
            if curr.len() >= 2 {
                tokens.push(std::mem::take(&mut curr));
            } else {
                curr.clear();
            }
        }
    }
    if curr.len() >= 2 {
        tokens.push(curr);
    }
    tokens
}

/// Fast BM25 (k1=1.5, b=0.75) lexical top-K ranker over a corpus of tool/memory descriptions.
pub fn bm25_top_k(docs: &[String], query: &str, k: usize) -> Vec<(usize, f32)> {
    let n_docs = docs.len();
    if n_docs == 0 || k == 0 {
        return Vec::new();
    }
    let q_terms: Vec<String> = {
        let mut seen = HashSet::new();
        tokenize_ascii_lower(query)
            .into_iter()
            .filter(|t| seen.insert(t.clone()))
            .collect()
    };
    if q_terms.is_empty() {
        return Vec::new();
    }

    let q_set: HashSet<&str> = q_terms.iter().map(|s| s.as_str()).collect();
    let mut doc_tf: Vec<HashMap<String, usize>> = Vec::with_capacity(n_docs);
    let mut doc_lens: Vec<usize> = Vec::with_capacity(n_docs);
    let mut df: HashMap<String, usize> = HashMap::new();
    let mut total_len: usize = 0;

    for doc in docs {
        let toks = tokenize_ascii_lower(doc);
        let dlen = toks.len();
        total_len += dlen;
        doc_lens.push(dlen);

        let mut tf: HashMap<String, usize> = HashMap::new();
        for tok in toks {
            if q_set.contains(tok.as_str()) {
                *tf.entry(tok).or_insert(0) += 1;
            }
        }
        for term in tf.keys() {
            *df.entry(term.clone()).or_insert(0) += 1;
        }
        doc_tf.push(tf);
    }

    let avgdl = (total_len.max(1) as f32) / (n_docs as f32);
    let k1 = 1.5f32;
    let b = 0.75f32;
    let n_f = n_docs as f32;

    let mut scores: Vec<(usize, f32)> = Vec::new();
    for (idx, tf_map) in doc_tf.iter().enumerate() {
        if tf_map.is_empty() {
            continue;
        }
        let dlen = doc_lens[idx] as f32;
        let mut score = 0.0f32;
        for (term, &freq) in tf_map {
            let df_t = *df.get(term).unwrap_or(&0) as f32;
            let idf = ((n_f - df_t + 0.5) / (df_t + 0.5) + 1.0).ln();
            let f = freq as f32;
            score += idf * ((f * (k1 + 1.0)) / (f + k1 * (1.0 - b + b * (dlen / avgdl))));
        }
        if score > 0.0 {
            scores.push((idx, score));
        }
    }

    if scores.is_empty() {
        return scores;
    }
    let top_n = k.min(scores.len());
    scores.select_nth_unstable_by(top_n - 1, |a, b| {
        b.1.partial_cmp(&a.1).unwrap_or(Ordering::Equal)
    });
    scores.truncate(top_n);
    scores.sort_unstable_by(|a, b| b.1.partial_cmp(&a.1).unwrap_or(Ordering::Equal));
    scores
}

/// Fast single-pass longest-first literal secret scrubber using a 256-entry first-byte index.
pub fn scrub_literals_fast(text: &str, literals: &[String], replacement: &str) -> String {
    if text.is_empty() || literals.is_empty() {
        return text.to_string();
    }
    // Group non-empty literals by first byte, sorted longest-first within each bucket.
    let mut buckets: [Vec<&[u8]>; 256] = std::array::from_fn(|_| Vec::new());
    let mut any_literal = false;
    for lit in literals {
        let bytes = lit.as_bytes();
        if !bytes.is_empty() {
            buckets[bytes[0] as usize].push(bytes);
            any_literal = true;
        }
    }
    if !any_literal {
        return text.to_string();
    }
    for bucket in &mut buckets {
        if bucket.len() > 1 {
            bucket.sort_unstable_by(|a, b| b.len().cmp(&a.len()));
            bucket.dedup();
        }
    }

    let hay = text.as_bytes();
    let rep = replacement.as_bytes();
    let mut out: Vec<u8> = Vec::with_capacity(hay.len());
    let mut i = 0usize;
    let mut dirty = false;

    while i < hay.len() {
        let b = hay[i];
        let bucket = &buckets[b as usize];
        let mut matched_len = 0usize;
        if !bucket.is_empty() {
            let rem = &hay[i..];
            for cand in bucket {
                if rem.len() >= cand.len() && &rem[..cand.len()] == *cand {
                    matched_len = cand.len();
                    break;
                }
            }
        }
        if matched_len > 0 {
            out.extend_from_slice(rep);
            i += matched_len;
            dirty = true;
        } else {
            out.push(b);
            i += 1;
        }
    }

    if !dirty {
        text.to_string()
    } else {
        // Safe because `text` and `replacement` are valid UTF-8 and matched literals are full UTF-8 strings.
        String::from_utf8(out).unwrap_or_else(|_| text.to_string())
    }
}

/// Linear-time `O(n)` URL credential scrubber (`scheme://user:p@ss@host` -> `scheme://[redacted]@host`).
/// Exact parity with `_scrub_url_credentials_linear` in `distr/core/secret_redaction.py`.
pub fn scrub_url_credentials_fast(text: &str) -> String {
    if !text.contains("://") {
        return text.to_string();
    }
    let mut out = String::with_capacity(text.len());
    let bytes = text.as_bytes();
    let mut i = 0usize;

    while i < bytes.len() {
        if bytes[i].is_ascii_whitespace() {
            out.push(bytes[i] as char);
            i += 1;
            continue;
        }
        let tok_start = i;
        while i < bytes.len() && !bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        let raw_tok = &text[tok_start..i];
        if !raw_tok.contains("://") {
            out.push_str(raw_tok);
            continue;
        }

        let mut end = raw_tok.len();
        while end > 0 {
            let ch = raw_tok.as_bytes()[end - 1];
            if matches!(ch, b')' | b',' | b'.' | b';' | b'\'' | b'"') {
                end -= 1;
            } else {
                break;
            }
        }
        let token = &raw_tok[..end];
        let trail = &raw_tok[end..];

        if let Some(scheme_pos) = token.find("://") {
            if let Some(at_pos) = token.rfind('@') {
                if at_pos >= scheme_pos + 3 {
                    let creds = &token[scheme_pos + 3..at_pos];
                    out.push_str(&token[..scheme_pos]);
                    out.push_str("://");
                    if let Some(colon_pos) = creds.find(':') {
                        if !creds.contains('@') && !creds.contains('/') {
                            out.push_str(&creds[..colon_pos]);
                            out.push_str(":[redacted]");
                        } else {
                            out.push_str("[redacted]");
                        }
                    } else {
                        out.push_str("[redacted]");
                    }
                    out.push_str(&token[at_pos..]);
                    out.push_str(trail);
                    continue;
                }
            }
        }
        out.push_str(raw_tok);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_top_k_cosine_f32_order() {
        let rows: [[f32; 3]; 3] = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.6, 0.8, 0.0]];
        let mut mat = Vec::new();
        for r in rows {
            for v in r {
                mat.extend_from_slice(&v.to_le_bytes());
            }
        }
        let mut q = Vec::new();
        for v in [0.0f32, 1.0, 0.0] {
            q.extend_from_slice(&v.to_le_bytes());
        }
        let top = top_k_cosine_f32(&mat, 3, 3, &q, 2);
        assert_eq!(top.len(), 2);
        assert_eq!(top[0].0, 1);
        assert_eq!(top[1].0, 2);
    }

    #[test]
    fn test_bm25_top_k() {
        let docs = vec![
            "Read and search Gmail emails and Google Calendar".to_string(),
            "Run shell commands in terminal".to_string(),
            "Inspect kanban board tickets and sprint status".to_string(),
        ];
        let res = bm25_top_k(&docs, "search gmail calendar", 2);
        assert_eq!(res[0].0, 0);
    }

    #[test]
    fn test_scrub_literals_longest_first_and_url() {
        let lits = vec!["secret_1234".to_string(), "secret_1234_longtail".to_string()];
        let out = scrub_literals_fast("tok=secret_1234_longtail ok", &lits, "[redacted]");
        assert_eq!(out, "tok=[redacted] ok");

        let sample_url = concat!("db=postgres://", "admin", ":", "p@ss/word@db.internal:5432/app, done");
        let url_out = scrub_url_credentials_fast(sample_url);
        assert_eq!(url_out, "db=postgres://[redacted]@db.internal:5432/app, done");
    }
}
