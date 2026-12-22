//! GIL-free audio DSP primitives: RMS dBFS, phase-continuous linear resampling,
//! circular reference-buffer pulls, and instant barge-in PCM16 fade-out.

/// Compute RMS level in dBFS for little-endian signed 16-bit PCM bytes.
/// Matches `distr.core.audio.vad_noise_escape.rms_dbfs` exactly.
pub fn rms_dbfs_pcm16(pcm: &[u8]) -> f64 {
    let n_samples = pcm.len() / 2;
    if n_samples == 0 {
        return -120.0;
    }
    let mut sum_sq: u64 = 0;
    for chunk in pcm[..n_samples * 2].chunks_exact(2) {
        let s = i16::from_le_bytes([chunk[0], chunk[1]]) as i64;
        sum_sq += (s * s) as u64;
    }
    if sum_sq == 0 {
        return -120.0;
    }
    let mean_sq = (sum_sq as f64) / (n_samples as f64);
    20.0 * (mean_sq.sqrt() / 32768.0).log10()
}

/// Phase-continuous linear interpolation resampler matching `LinearStreamResampler.process`.
/// Returns `(resampled_output, next_carry, next_phase)`.
pub fn resample_linear_f32_step(
    carry: &[f32],
    chunk: &[f32],
    source_rate: u32,
    target_rate: u32,
    phase: f64,
) -> (Vec<f32>, Vec<f32>, f64) {
    if chunk.is_empty() {
        return (Vec::new(), carry.to_vec(), phase);
    }
    if source_rate == 0 || target_rate == 0 || source_rate == target_rate {
        return (chunk.to_vec(), carry.to_vec(), phase);
    }

    let total_len = carry.len() + chunk.len();
    if total_len < 2 {
        let mut combined = Vec::with_capacity(total_len);
        combined.extend_from_slice(carry);
        combined.extend_from_slice(chunk);
        return (Vec::new(), combined, phase);
    }

    let mut data = Vec::with_capacity(total_len);
    data.extend_from_slice(carry);
    data.extend_from_slice(chunk);

    let step = (source_rate as f64) / (target_rate as f64);
    let last_index = (total_len - 1) as f64;
    let est_out = (((last_index - phase).max(0.0)) / step).ceil() as usize + 1;
    let mut out = Vec::with_capacity(est_out);

    let mut pos = phase;
    while pos < last_index {
        let idx = pos as usize;
        let frac = (pos - (idx as f64)) as f32;
        let s0 = data[idx];
        let s1 = data[idx + 1];
        out.push(s0 * (1.0 - frac) + s1 * frac);
        pos += step;
    }

    let consumed = pos as usize;
    if consumed >= total_len {
        (out, Vec::new(), 0.0)
    } else {
        (out, data[consumed..].to_vec(), pos - (consumed as f64))
    }
}

/// Fast circular ring-buffer slice pull for `ReferenceBuffer.pull` in `echo_canceller.py`.
pub fn ring_buffer_pull_f32(
    buf: &[f32],
    write_pos: usize,
    num_samples: usize,
    delay_samples: usize,
) -> Vec<f32> {
    let mut output = vec![0.0f32; num_samples];
    let max_samples = buf.len();
    if max_samples == 0 || write_pos == 0 || num_samples == 0 {
        return output;
    }
    let end_abs = write_pos.saturating_sub(delay_samples);
    let start_abs = end_abs.saturating_sub(num_samples);
    let available_start = write_pos.saturating_sub(max_samples);
    let read_start = start_abs.max(available_start);
    if read_start >= end_abs {
        return output;
    }
    let count = end_abs - read_start;
    let dest_offset = num_samples - count;
    let ring_start = read_start % max_samples;
    if ring_start + count <= max_samples {
        output[dest_offset..dest_offset + count]
            .copy_from_slice(&buf[ring_start..ring_start + count]);
    } else {
        let first = max_samples - ring_start;
        output[dest_offset..dest_offset + first].copy_from_slice(&buf[ring_start..max_samples]);
        output[dest_offset + first..dest_offset + count]
            .copy_from_slice(&buf[0..(count - first)]);
    }
    output
}

/// Apply a smooth cosine barge-in fade-out over the tail (or full length) of a PCM16 buffer.
pub fn apply_fade_out_pcm16(pcm: &[u8], fade_ms: f32, sample_rate: u32) -> Vec<u8> {
    let n_samples = pcm.len() / 2;
    if n_samples == 0 {
        return Vec::new();
    }
    let mut out = pcm[..n_samples * 2].to_vec();
    let fade_samples = (((fade_ms.max(0.0) * (sample_rate as f32)) / 1000.0).round() as usize)
        .clamp(1, n_samples);
    let start = n_samples - fade_samples;
    let denom = fade_samples.max(1) as f32;
    for i in 0..fade_samples {
        let idx = (start + i) * 2;
        let sample = i16::from_le_bytes([out[idx], out[idx + 1]]) as f32;
        let t = (i as f32) / denom;
        let gain = 0.5 * (1.0 + (std::f32::consts::PI * t).cos());
        let scaled = (sample * gain).round().clamp(-32768.0, 32767.0) as i16;
        let b = scaled.to_le_bytes();
        out[idx] = b[0];
        out[idx + 1] = b[1];
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_rms_dbfs_silence_and_fullscale() {
        assert_eq!(rms_dbfs_pcm16(&[]), -120.0);
        assert_eq!(rms_dbfs_pcm16(&[0u8; 64]), -120.0);
        let mut tone = Vec::new();
        for _ in 0..160 {
            tone.extend_from_slice(&16384i16.to_le_bytes());
        }
        let db = rms_dbfs_pcm16(&tone);
        assert!((db - (-6.0206)).abs() < 0.01, "got {db}");
    }

    #[test]
    fn test_linear_resampler_continuity() {
        let ramp: Vec<f32> = (0..480).map(|i| i as f32 / 480.0).collect();
        let (out1, carry1, phase1) = resample_linear_f32_step(&[], &ramp[..240], 24000, 48000, 0.0);
        let (out2, _carry2, _phase2) =
            resample_linear_f32_step(&carry1, &ramp[240..], 24000, 48000, phase1);
        assert!(out1.len() >= 475);
        assert!(out2.len() >= 475);
        // Check smooth transition across chunk boundary
        let diff = (out2[0] - *out1.last().unwrap()).abs();
        assert!(diff < 0.01, "discontinuity at boundary: {diff}");
    }

    #[test]
    fn test_ring_buffer_pull_wraparound() {
        let buf: Vec<f32> = (0..10).map(|i| i as f32).collect();
        // write_pos=13 wraps around buffer of len 10; latest 4 samples are indices 9, 0, 1, 2
        let pulled = ring_buffer_pull_f32(&buf, 13, 4, 0);
        assert_eq!(pulled, vec![9.0, 0.0, 1.0, 2.0]);
    }
}
