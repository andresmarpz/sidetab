/// Normalizes H.264 Annex-B (3-byte or 4-byte start codes) and ensures keyframes
/// start with `00 00 00 01 <SPS> 00 00 00 01 <PPS>` followed by the slice NALs.
#[derive(Default)]
pub struct AnnexBNormalizer {
    sps: Vec<Vec<u8>>,
    pps: Vec<Vec<u8>>,
}

impl AnnexBNormalizer {
    pub fn new() -> Self {
        Self::default()
    }

    /// Seeds SPS/PPS from an out-of-band `MF_MT_MPEG_SEQUENCE_HEADER` Annex-B blob if available.
    pub fn seed_parameter_sets(&mut self, blob: &[u8]) {
        for nal in split_annex_b_nals(blob) {
            self.observe_param_set(nal);
        }
    }

    fn observe_param_set(&mut self, nal: &[u8]) {
        if nal.is_empty() {
            return;
        }
        match nal[0] & 0x1f {
            7 => {
                if !self.sps.iter().any(|s| s.as_slice() == nal) {
                    self.sps.clear();
                    self.sps.push(nal.to_vec());
                }
            }
            8 => {
                if !self.pps.iter().any(|p| p.as_slice() == nal) {
                    self.pps.clear();
                    self.pps.push(nal.to_vec());
                }
            }
            _ => {}
        }
    }

    /// Normalizes one encoded access unit. Returns `(annex_b_bytes, is_keyframe)`.
    pub fn normalize(&mut self, raw: &[u8], hinted_keyframe: bool) -> Option<(Vec<u8>, bool)> {
        let nals = split_annex_b_nals(raw);
        if nals.is_empty() {
            return None;
        }

        let mut has_idr = false;
        let mut frame_sps: Vec<&[u8]> = Vec::new();
        let mut frame_pps: Vec<&[u8]> = Vec::new();
        let mut other_nals: Vec<&[u8]> = Vec::new();

        for nal in nals {
            if nal.is_empty() {
                continue;
            }
            let nal_type = nal[0] & 0x1f;
            match nal_type {
                7 => {
                    self.observe_param_set(nal);
                    frame_sps.push(nal);
                }
                8 => {
                    self.observe_param_set(nal);
                    frame_pps.push(nal);
                }
                9 => {
                    // Drop Access Unit Delimiters so keyframes start directly with SPS + PPS.
                }
                5 => {
                    has_idr = true;
                    other_nals.push(nal);
                }
                _ => {
                    other_nals.push(nal);
                }
            }
        }

        if other_nals.is_empty() {
            return None;
        }

        let is_keyframe = hinted_keyframe || has_idr;
        let mut out = Vec::with_capacity(raw.len() + 64);

        if is_keyframe {
            if !frame_sps.is_empty() {
                for s in &frame_sps {
                    push_nal(&mut out, s);
                }
            } else {
                for s in &self.sps {
                    push_nal(&mut out, s);
                }
            }
            if !frame_pps.is_empty() {
                for p in &frame_pps {
                    push_nal(&mut out, p);
                }
            } else {
                for p in &self.pps {
                    push_nal(&mut out, p);
                }
            }
        }

        for nal in other_nals {
            push_nal(&mut out, nal);
        }

        Some((out, is_keyframe))
    }
}

fn push_nal(out: &mut Vec<u8>, nal: &[u8]) {
    out.extend_from_slice(&[0, 0, 0, 1]);
    out.extend_from_slice(nal);
}

/// Splits an Annex-B byte stream (3-byte `00 00 01` or 4-byte `00 00 00 01` start codes) into raw NAL payloads.
pub fn split_annex_b_nals(data: &[u8]) -> Vec<&[u8]> {
    let mut starts: Vec<(usize, usize)> = Vec::new();
    let mut i = 0;
    while i + 2 < data.len() {
        if data[i] == 0 && data[i + 1] == 0 {
            if data[i + 2] == 1 {
                starts.push((i, i + 3));
                i += 3;
                continue;
            } else if i + 3 < data.len() && data[i + 2] == 0 && data[i + 3] == 1 {
                starts.push((i, i + 4));
                i += 4;
                continue;
            }
        }
        i += 1;
    }

    let mut nals = Vec::with_capacity(starts.len());
    for idx in 0..starts.len() {
        let payload_start = starts[idx].1;
        let payload_end = if idx + 1 < starts.len() {
            starts[idx + 1].0
        } else {
            data.len()
        };
        if payload_start < payload_end {
            nals.push(&data[payload_start..payload_end]);
        }
    }
    nals
}

pub fn nal_types(data: &[u8]) -> Vec<u8> {
    split_annex_b_nals(data)
        .into_iter()
        .filter_map(|n| n.first().map(|b| b & 0x1f))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalizes_3byte_codes_strips_aud_and_reinjects_cached_sps_pps() {
        let mut norm = AnnexBNormalizer::new();
        // AUD + 3-byte SPS + 3-byte PPS + 3-byte IDR
        let first = [
            0, 0, 0, 1, 0x09, 0x10,
            0, 0, 1, 0x67, 0x64, 0x00, 0x2a,
            0, 0, 1, 0x68, 0xee, 0x3c, 0x80,
            0, 0, 1, 0x65, 0x88, 0x84,
        ];
        let (out1, key1) = norm.normalize(&first, true).unwrap();
        assert!(key1);
        assert!(out1.starts_with(&[0, 0, 0, 1, 0x67]));
        assert_eq!(nal_types(&out1), vec![7, 8, 5]);

        // Subsequent IDR without SPS/PPS must get cached SPS+PPS prepended.
        let second_idr = [0, 0, 1, 0x65, 0xaa, 0xbb];
        let (out2, key2) = norm.normalize(&second_idr, false).unwrap();
        assert!(key2);
        assert_eq!(nal_types(&out2), vec![7, 8, 5]);

        // Non-IDR P-frame gets 4-byte start code without SPS/PPS.
        let p_frame = [0, 0, 1, 0x41, 0x9a, 0x01];
        let (out3, key3) = norm.normalize(&p_frame, false).unwrap();
        assert!(!key3);
        assert!(out3.starts_with(&[0, 0, 0, 1, 0x41]));
        assert_eq!(nal_types(&out3), vec![1]);
    }
}
