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

/// Zero-allocation mean absolute RGB difference inside `[x0..x1, y0..y1]` of two raw RGB24 frames.
/// Returns `255.0` if inputs are invalid or mismatched.
pub fn patch_mean_abs_diff_rgb(
    a: &[u8],
    b: &[u8],
    width: usize,
    height: usize,
    x0: usize,
    y0: usize,
    x1: usize,
    y1: usize,
) -> f64 {
    let expected = width.saturating_mul(height).saturating_mul(3);
    if expected == 0 || a.len() < expected || b.len() < expected {
        return 255.0;
    }
    let rx0 = x0.min(width);
    let rx1 = x1.min(width);
    let ry0 = y0.min(height);
    let ry1 = y1.min(height);
    if rx1 <= rx0 || ry1 <= ry0 {
        return 255.0;
    }
    let stride = width * 3;
    let row_bytes = (rx1 - rx0) * 3;
    let mut acc: u64 = 0;
    let mut count: u64 = 0;
    for y in ry0..ry1 {
        let start = y * stride + rx0 * 3;
        let sa = &a[start..start + row_bytes];
        let sb = &b[start..start + row_bytes];
        for i in 0..row_bytes {
            acc += sa[i].abs_diff(sb[i]) as u64;
        }
        count += row_bytes as u64;
    }
    if count == 0 {
        255.0
    } else {
        (acc as f64) / (count as f64)
    }
}

/// GIL-free directional local-pane scroll detector over raw RGB24 frames.
/// Returns `(moved, direction_matched, estimated_delta_px, confidence)`.
/// `dy > 0` means scrolling down (content shifts UP, negative row delta).
/// `dy < 0` means scrolling up (content shifts DOWN, positive row delta).
pub fn detect_local_pane_scroll_rgb(
    a: &[u8],
    b: &[u8],
    width: usize,
    height: usize,
    cx: usize,
    cy: usize,
    dy: i32,
) -> (bool, bool, i32, f64) {
    let expected = width.saturating_mul(height).saturating_mul(3);
    if expected == 0 || width < 32 || height < 32 || dy == 0 || a.len() < expected || b.len() < expected {
        return (false, false, 0, 0.0);
    }
    let cx = cx.min(width - 1);
    let cy = cy.min(height - 1);
    let stride = width * 3;

    let half_h = ((height as f64 * 0.38) as usize).max(16);
    let half_w = ((width as f64 * 0.18) as usize).max(12);
    let col_step = (half_w / 6).max(2);

    let x_start = cx.saturating_sub(half_w).max(2);
    let x_end = (cx + half_w).min(width.saturating_sub(2));
    let mut xs: Vec<usize> = Vec::with_capacity(16);
    let mut x = x_start;
    while x < x_end {
        if x.abs_diff(cx) > 10 {
            xs.push(x);
        }
        x += col_step;
    }
    if xs.is_empty() {
        xs.push((cx + 14).min(width.saturating_sub(3)).max(2));
    }

    let y_top = cy.saturating_sub(half_h).max(2);
    let y_bot = (cy + half_h).min(height.saturating_sub(2));
    if y_bot <= y_top + 4 {
        return (false, false, 0, 0.0);
    }
    let max_shift = ((((y_bot - y_top) as f64) * 0.65) as usize).min(140).max(4);
    let row_step = ((y_bot - y_top) / 70).max(1);
    let n_pts = xs.len();

    // Precompute channel-alternating row signatures for rows in [0..height]
    let mut sig_a: Vec<u8> = vec![0u8; height * n_pts];
    let mut sig_b: Vec<u8> = vec![0u8; height * n_pts];
    for row in 0..height {
        let base_in = row * stride;
        let base_out = row * n_pts;
        for (i, &px) in xs.iter().enumerate() {
            let off = base_in + px * 3 + (i % 3);
            sig_a[base_out + i] = a[off];
            sig_b[base_out + i] = b[off];
        }
    }

    let shift_span = 2 * max_shift + 1;
    let mut votes: Vec<f64> = vec![0.0; shift_span];
    let mut changed_rows: usize = 0;
    let mut fits: Vec<isize> = Vec::with_capacity(28);

    let mut row = y_top;
    while row < y_bot {
        if row.abs_diff(cy) <= 14 {
            row += row_step;
            continue;
        }
        let ra = &sig_a[row * n_pts..(row + 1) * n_pts];
        let rb = &sig_b[row * n_pts..(row + 1) * n_pts];
        let mut self_diff: usize = 0;
        let mut min_v: u8 = 255;
        let mut max_v: u8 = 0;
        for i in 0..n_pts {
            let va = ra[i];
            if va < min_v {
                min_v = va;
            }
            if va > max_v {
                max_v = va;
            }
            self_diff += va.abs_diff(rb[i]) as usize;
        }
        if self_diff < n_pts * 3 {
            row += row_step;
            continue;
        }
        changed_rows += 1;
        let limit = ((self_diff as f64) * 0.35) as usize;
        let limit = limit.max(n_pts * 2);
        fits.clear();
        let lo = row.saturating_sub(max_shift).max(1);
        let hi = (row + max_shift + 1).min(height.saturating_sub(1));
        for other in lo..hi {
            if other.abs_diff(row) < 2 {
                continue;
            }
            let ro = &sig_b[other * n_pts..(other + 1) * n_pts];
            let mut d: usize = 0;
            for i in 0..n_pts {
                d += ra[i].abs_diff(ro[i]) as usize;
                if d > limit {
                    break;
                }
            }
            if d <= limit {
                fits.push(other as isize - row as isize);
                if fits.len() > 25 {
                    break;
                }
            }
        }
        if !fits.is_empty() && fits.len() <= 25 {
            let is_flat = max_v.saturating_sub(min_v) <= 6;
            let weight = (if is_flat { 0.1 } else { 1.0 }) / (fits.len() as f64);
            for &sh in &fits {
                let idx = (sh + max_shift as isize) as usize;
                if idx < shift_span {
                    votes[idx] += weight;
                }
            }
        }
        row += row_step;
    }

    if changed_rows < 2 {
        return (false, false, 0, 0.0);
    }
    let mut best_shift: i32 = 0;
    let mut best_score: f64 = 0.0;
    let mut total_votes: f64 = 0.0;
    for i in 0..shift_span {
        total_votes += votes[i];
        let prev = if i > 0 { votes[i - 1] } else { 0.0 };
        let next = if i + 1 < shift_span { votes[i + 1] } else { 0.0 };
        let clustered = prev + votes[i] + next;
        if clustered > best_score {
            best_score = clustered;
            best_shift = i as i32 - max_shift as i32;
        }
    }
    if total_votes <= 0.0 {
        return (false, false, 0, 0.0);
    }
    let confidence = ((best_score / (total_votes * 0.45).max(2.0)).min(1.0) * 1000.0).round() / 1000.0;
    let expected_sign: i32 = if dy > 0 { -1 } else { 1 };
    let direction_matched = (best_shift * expected_sign) > 0;
    let moved = direction_matched && best_score >= 1.5 && best_shift.abs() >= 2;
    (moved, direction_matched, best_shift, confidence)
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
