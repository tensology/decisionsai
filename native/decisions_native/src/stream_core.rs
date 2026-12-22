//! Streaming LLM delta utilities & single-pass grayscale frame diffing.

/// Mean absolute difference between two equal-length grayscale buffers (0.0..=255.0).
pub fn gray_diff_mean(a: &[u8], b: &[u8]) -> f64 {
    let n = a.len().min(b.len());
    if n == 0 {
        return 255.0;
    }
    let mut acc: u64 = 0;
    for i in 0..n {
        acc += a[i].abs_diff(b[i]) as u64;
    }
    (acc as f64) / (n as f64)
}

/// Single-pass changed-pixel bounding box `(x0, y0, x1_excl, y1_excl)` matching PIL `mask.getbbox()`.
pub fn gray_diff_bbox(
    a: &[u8],
    b: &[u8],
    width: usize,
    height: usize,
    cutoff: u8,
) -> Option<(usize, usize, usize, usize)> {
    let total = width * height;
    if total == 0 || a.len() < total || b.len() < total {
        return None;
    }
    let mut min_x = width;
    let mut min_y = height;
    let mut max_x = 0usize;
    let mut max_y = 0usize;
    let mut found = false;

    for y in 0..height {
        let row_off = y * width;
        let ra = &a[row_off..row_off + width];
        let rb = &b[row_off..row_off + width];
        for x in 0..width {
            if ra[x].abs_diff(rb[x]) >= cutoff {
                if x < min_x {
                    min_x = x;
                }
                if x > max_x {
                    max_x = x;
                }
                if y < min_y {
                    min_y = y;
                }
                if y > max_y {
                    max_y = y;
                }
                found = true;
            }
        }
    }

    if !found {
        None
    } else {
        Some((min_x, min_y, max_x + 1, max_y + 1))
    }
}

/// Fast zero-copy-when-clean replacement of Unicode em/en dashes in streamed deltas.
pub fn normalize_stream_dashes(text: &str) -> String {
    if !text.contains('\u{2014}') && !text.contains('\u{2013}') && !text.contains('\u{2015}') {
        return text.to_string();
    }
    let mut out = String::with_capacity(text.len());
    for ch in text.chars() {
        match ch {
            '\u{2014}' | '\u{2013}' | '\u{2015}' => out.push('-'),
            _ => out.push(ch),
        }
    }
    out
}

/// Stateful zero-regex incremental clause chunker for low-latency streaming TTS.
/// Emits natural spoken clauses (6-18 words) on sentence punctuation or soft clause boundaries
/// so TTS can synthesize Clause #1 while the LLM is still generating Clause #2.
#[derive(Debug, Clone)]
pub struct ClauseChunkerCore {
    buf: String,
    min_words: usize,
    soft_words: usize,
    max_words: usize,
    in_code_fence: bool,
}

impl ClauseChunkerCore {
    pub fn new(min_words: usize, soft_words: usize, max_words: usize) -> Self {
        Self {
            buf: String::new(),
            min_words: min_words.max(2),
            soft_words: soft_words.max(min_words.max(2)),
            max_words: max_words.max(soft_words.max(8)),
            in_code_fence: false,
        }
    }

    pub fn reset(&mut self) {
        self.buf.clear();
        self.in_code_fence = false;
    }

    pub fn push(&mut self, delta: &str) -> Vec<String> {
        let mut emitted = Vec::new();
        if delta.is_empty() {
            return emitted;
        }
        let clean_delta = normalize_stream_dashes(delta);
        self.buf.push_str(&clean_delta);

        loop {
            // Handle fenced code blocks by skipping them silently for spoken TTS
            if let Some(fence_pos) = self.buf.find("```") {
                if !self.in_code_fence {
                    let before = self.buf[..fence_pos].trim().to_string();
                    if !before.is_empty() {
                        emitted.push(Self::clean_spoken(&before));
                    }
                    self.buf = self.buf[fence_pos + 3..].to_string();
                    self.in_code_fence = true;
                    continue;
                } else {
                    self.buf = self.buf[fence_pos + 3..].to_string();
                    self.in_code_fence = false;
                    continue;
                }
            }
            if self.in_code_fence {
                break;
            }

            let Some(split_idx) = self.find_split_boundary() else {
                break;
            };
            let head = self.buf[..split_idx].trim().to_string();
            let tail = self.buf[split_idx..].trim_start().to_string();
            self.buf = tail;
            let spoken = Self::clean_spoken(&head);
            if !spoken.is_empty() {
                emitted.push(spoken);
            }
        }
        emitted
    }

    pub fn flush(&mut self) -> Option<String> {
        if self.in_code_fence {
            self.reset();
            return None;
        }
        let rem = Self::clean_spoken(self.buf.trim());
        self.buf.clear();
        if rem.is_empty() {
            None
        } else {
            Some(rem)
        }
    }

    fn find_split_boundary(&self) -> Option<usize> {
        let bytes = self.buf.as_bytes();
        let mut words = 0usize;
        let mut in_word = false;
        let mut last_soft_idx: Option<usize> = None;

        for (idx, ch) in self.buf.char_indices() {
            let next_idx = idx + ch.len_utf8();
            if ch.is_whitespace() {
                if in_word {
                    words += 1;
                    in_word = false;
                }
                if words >= self.max_words {
                    return Some(last_soft_idx.unwrap_or(idx));
                }
                continue;
            }
            if !in_word {
                in_word = true;
            }

            let followed_by_space_or_nl =
                next_idx < bytes.len() && bytes[next_idx].is_ascii_whitespace();
            let curr_words = words + usize::from(in_word);

            // Hard sentence boundary: `. ! ?` or newline
            if matches!(ch, '.' | '!' | '?') && followed_by_space_or_nl && curr_words >= self.min_words {
                return Some(next_idx);
            }
            if ch == '\n' && curr_words >= self.min_words {
                return Some(next_idx);
            }
            // Soft clause boundary: `, ; :`
            if matches!(ch, ',' | ';' | ':') && followed_by_space_or_nl {
                last_soft_idx = Some(next_idx);
                if curr_words >= self.soft_words {
                    return Some(next_idx);
                }
            }
        }
        None
    }

    fn clean_spoken(s: &str) -> String {
        let mut out = String::with_capacity(s.len());
        let mut prev_space = false;
        for ch in s.chars() {
            if matches!(ch, '*' | '`' | '#') {
                continue;
            }
            if ch.is_whitespace() {
                if !prev_space && !out.is_empty() {
                    out.push(' ');
                    prev_space = true;
                }
            } else {
                out.push(ch);
                prev_space = false;
            }
        }
        out.trim().to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_gray_diff_mean_and_bbox() {
        let a = vec![100u8; 96 * 60];
        let mut b = a.clone();
        assert_eq!(gray_diff_mean(&a, &b), 0.0);
        assert_eq!(gray_diff_bbox(&a, &b, 96, 60, 14), None);

        b[10 * 96 + 20] = 200;
        b[15 * 96 + 30] = 180;
        assert!(gray_diff_mean(&a, &b) > 0.0);
        assert_eq!(gray_diff_bbox(&a, &b, 96, 60, 14), Some((20, 10, 31, 16)));
    }

    #[test]
    fn test_clause_chunker_streaming() {
        let mut cc = ClauseChunkerCore::new(4, 7, 14);
        let c1 = cc.push("Hello there, I checked your build ");
        assert!(c1.is_empty());
        let c2 = cc.push("status today. Everything passed with zero errors!");
        assert_eq!(c2.len(), 1);
        assert_eq!(c2[0], "Hello there, I checked your build status today.");
        let tail = cc.flush();
        assert_eq!(tail.as_deref(), Some("Everything passed with zero errors!"));
    }
}
