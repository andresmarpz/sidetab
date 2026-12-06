use std::thread;

use crate::tiles::DirtyRect;

pub const BLOCK_SIZE: u32 = 64;
/// Classic still rect row cap; hybrid USB stills keep the same cap.
pub const MAX_STILL_BLOCK_ROWS: usize = 5;
pub const STILL_MAX_BLOCK_ROWS_USB: usize = MAX_STILL_BLOCK_ROWS;
/// Hybrid Wi-Fi stills use shorter rects so one fits between video frames (spec §7.2).
pub const STILL_MAX_BLOCK_ROWS_WIFI: usize = 3;
/// Most still bytes the hybrid queue may have in flight (spec §7.3).
pub const STILL_INFLIGHT_USB_BYTES: usize = 393_216;
pub const STILL_INFLIGHT_WIFI_BYTES: usize = 131_072;
pub const USB_BYTES_PER_SECOND: f64 = 24_000_000.0;
pub const WIFI_BYTES_PER_SECOND: f64 = 8_000_000.0;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BlockRect {
    pub col_start: usize,
    pub col_end: usize,
    pub row_start: usize,
    pub row_end: usize,
    pub x: u32,
    pub y: u32,
    pub width: u32,
    pub height: u32,
}

#[derive(Debug, Clone)]
pub struct BlockMask {
    pub cols: usize,
    pub rows: usize,
    pub width_px: u32,
    pub height_px: u32,
    words: Vec<u64>,
}

impl BlockMask {
    pub fn new(cols: usize, rows: usize, width_px: u32, height_px: u32) -> Self {
        let count = cols * rows;
        let words = vec![0u64; count.div_ceil(64)];
        Self {
            cols,
            rows,
            width_px,
            height_px,
            words,
        }
    }

    pub fn is_empty(&self) -> bool {
        self.words.iter().all(|&w| w == 0)
    }

    pub fn set(&mut self, index: usize) {
        self.words[index >> 6] |= 1u64 << (index & 63);
    }

    pub fn contains(&self, index: usize) -> bool {
        (self.words[index >> 6] & (1u64 << (index & 63))) != 0
    }

    pub fn set_all(&mut self) {
        let count = self.cols * self.rows;
        if count == 0 {
            return;
        }
        for w in &mut self.words {
            *w = u64::MAX;
        }
        let rem = count & 63;
        if rem != 0 {
            if let Some(last) = self.words.last_mut() {
                *last = (1u64 << rem) - 1;
            }
        }
    }

    pub fn clear(&mut self) {
        for w in &mut self.words {
            *w = 0;
        }
    }

    pub fn form_union(&mut self, other: &BlockMask) {
        if self.words.len() != other.words.len() {
            return;
        }
        for (a, &b) in self.words.iter_mut().zip(other.words.iter()) {
            *a |= b;
        }
    }

    pub fn for_each_set_index(&self, mut f: impl FnMut(usize)) {
        let count = self.cols * self.rows;
        for (word_idx, &orig) in self.words.iter().enumerate() {
            let mut word = orig;
            let base = word_idx << 6;
            while word != 0 {
                let bit = word.trailing_zeros() as usize;
                let idx = base + bit;
                if idx < count {
                    f(idx);
                }
                word &= word - 1;
            }
        }
    }

    pub fn merged_rects(&self, max_block_rows: Option<usize>) -> Vec<BlockRect> {
        #[derive(Clone, Copy)]
        struct ActiveRun {
            col_start: usize,
            col_end: usize,
            row_start: usize,
            row_end: usize,
        }

        let mut finished: Vec<ActiveRun> = Vec::new();
        let mut active: Vec<ActiveRun> = Vec::new();

        for row in 0..self.rows {
            let mut next_active: Vec<ActiveRun> = Vec::new();
            let mut col = 0;
            while col < self.cols {
                while col < self.cols && !self.contains(row * self.cols + col) {
                    col += 1;
                }
                if col >= self.cols {
                    break;
                }
                let start = col;
                while col < self.cols && self.contains(row * self.cols + col) {
                    col += 1;
                }
                let end = col;

                if let Some(pos) = active.iter().position(|r| {
                    r.col_start == start
                        && r.col_end == end
                        && r.row_end == row
                        && max_block_rows
                            .map(|lim| (r.row_end - r.row_start) < lim)
                            .unwrap_or(true)
                }) {
                    let mut run = active.remove(pos);
                    run.row_end = row + 1;
                    next_active.push(run);
                } else {
                    next_active.push(ActiveRun {
                        col_start: start,
                        col_end: end,
                        row_start: row,
                        row_end: row + 1,
                    });
                }
            }
            finished.extend(active);
            active = next_active;
        }
        finished.extend(active);

        finished
            .into_iter()
            .map(|run| {
                let x = run.col_start as u32 * BLOCK_SIZE;
                let y = run.row_start as u32 * BLOCK_SIZE;
                let x2 = (run.col_end as u32 * BLOCK_SIZE).min(self.width_px);
                let y2 = (run.row_end as u32 * BLOCK_SIZE).min(self.height_px);
                BlockRect {
                    col_start: run.col_start,
                    col_end: run.col_end,
                    row_start: run.row_start,
                    row_end: run.row_end,
                    x,
                    y,
                    width: x2 - x,
                    height: y2 - y,
                }
            })
            .collect()
    }
}

pub struct StillTracker {
    pub width_px: u32,
    pub height_px: u32,
    pub cols: usize,
    pub rows: usize,

    settled: Vec<bool>,
    settled_count: usize,
    last_dirty_at: Vec<f64>,
    last_dirty_epoch: Vec<u64>,
    dirty_epoch: u64,
    has_received_frame: bool,

    bytes_per_second: f64,
    burst_bytes: f64,
    tokens: f64,
    last_refill_at: f64,
}

impl StillTracker {
    pub fn new(width_px: u32, height_px: u32, is_loopback: bool, now: f64) -> Self {
        let cols = width_px.div_ceil(BLOCK_SIZE) as usize;
        let rows = height_px.div_ceil(BLOCK_SIZE) as usize;
        let count = cols * rows;
        let bytes_per_second = if is_loopback {
            USB_BYTES_PER_SECOND
        } else {
            WIFI_BYTES_PER_SECOND
        };
        let burst_bytes = bytes_per_second * 0.2;
        Self {
            width_px,
            height_px,
            cols,
            rows,
            settled: vec![false; count],
            settled_count: 0,
            last_dirty_at: vec![now; count],
            last_dirty_epoch: vec![0; count],
            dirty_epoch: 0,
            has_received_frame: false,
            bytes_per_second,
            burst_bytes,
            tokens: burst_bytes,
            last_refill_at: now,
        }
    }

    pub fn settled_count(&self) -> usize {
        self.settled_count
    }

    pub fn empty_mask(&self) -> BlockMask {
        BlockMask::new(self.cols, self.rows, self.width_px, self.height_px)
    }

    pub fn full_mask(&self) -> BlockMask {
        let mut mask = self.empty_mask();
        mask.set_all();
        mask
    }

    pub fn settled_mask(&self) -> BlockMask {
        let mut mask = self.empty_mask();
        for (idx, &is_settled) in self.settled.iter().enumerate() {
            if is_settled {
                mask.set(idx);
            }
        }
        mask
    }

    pub fn mask_for_dirty_rects(&self, rects: &[DirtyRect], unknown: bool) -> BlockMask {
        if unknown || rects.is_empty() {
            return self.full_mask();
        }
        let mut mask = self.empty_mask();
        let max_w = self.width_px as i32;
        let max_h = self.height_px as i32;
        for raw in rects {
            let Some(clipped) = raw.clip(max_w, max_h) else {
                continue;
            };
            let c0 = (clipped.x as usize) / (BLOCK_SIZE as usize);
            let r0 = (clipped.y as usize) / (BLOCK_SIZE as usize);
            let c1 = (((clipped.x + clipped.width) as usize).div_ceil(BLOCK_SIZE as usize))
                .min(self.cols);
            let r1 = (((clipped.y + clipped.height) as usize).div_ceil(BLOCK_SIZE as usize))
                .min(self.rows);
            for row in r0..r1 {
                let row_off = row * self.cols;
                for col in c0..c1 {
                    mask.set(row_off + col);
                }
            }
        }
        mask
    }

    pub fn mark_dirty(&mut self, mask: &BlockMask, now: f64) {
        self.has_received_frame = true;
        if mask.is_empty() {
            return;
        }
        self.dirty_epoch = self.dirty_epoch.wrapping_add(1);
        let epoch = self.dirty_epoch;
        mask.for_each_set_index(|idx| {
            self.last_dirty_at[idx] = now;
            self.last_dirty_epoch[idx] = epoch;
        });
    }

    pub fn mark_all_dirty(&mut self, now: f64) -> BlockMask {
        let all = self.full_mask();
        self.dirty_epoch = self.dirty_epoch.wrapping_add(1);
        let epoch = self.dirty_epoch;
        for idx in 0..self.last_dirty_at.len() {
            self.last_dirty_at[idx] = now;
            self.last_dirty_epoch[idx] = epoch;
        }
        all
    }

    pub fn touch_all_quiet_start(&mut self, now: f64) {
        self.has_received_frame = true;
        self.dirty_epoch = self.dirty_epoch.wrapping_add(1);
        let epoch = self.dirty_epoch;
        for idx in 0..self.last_dirty_at.len() {
            self.last_dirty_at[idx] = now;
            self.last_dirty_epoch[idx] = epoch;
        }
    }

    pub fn consume_dirty_for_send(&mut self, mask: &BlockMask) -> Option<Vec<BlockRect>> {
        if self.settled_count == 0 || mask.is_empty() {
            return None;
        }
        mask.for_each_set_index(|idx| {
            if self.settled[idx] {
                self.settled[idx] = false;
                self.settled_count -= 1;
            }
        });
        let rects = mask.merged_rects(None);
        if rects.is_empty() {
            None
        } else {
            Some(rects)
        }
    }

    pub fn ready_rects(
        &self,
        now: f64,
        quiet_seconds: f64,
        max_block_rows: usize,
    ) -> Option<(Vec<BlockRect>, u64)> {
        if !self.has_received_frame {
            return None;
        }
        let mut ready = self.empty_mask();
        for idx in 0..self.settled.len() {
            if !self.settled[idx] && (now - self.last_dirty_at[idx]) >= quiet_seconds {
                ready.set(idx);
            }
        }
        if ready.is_empty() {
            return None;
        }
        let rects = ready.merged_rects(Some(max_block_rows));
        if rects.is_empty() {
            None
        } else {
            Some((rects, self.dirty_epoch))
        }
    }

    pub fn can_send_rect(&self, rect: &BlockRect, snapshot_epoch: u64) -> bool {
        for row in rect.row_start..rect.row_end {
            let row_off = row * self.cols;
            for col in rect.col_start..rect.col_end {
                let idx = row_off + col;
                if self.settled[idx] || self.last_dirty_epoch[idx] > snapshot_epoch {
                    return false;
                }
            }
        }
        true
    }

    pub fn mark_settled(&mut self, rect: &BlockRect) {
        for row in rect.row_start..rect.row_end {
            let row_off = row * self.cols;
            for col in rect.col_start..rect.col_end {
                let idx = row_off + col;
                if !self.settled[idx] {
                    self.settled[idx] = true;
                    self.settled_count += 1;
                }
            }
        }
    }

    pub fn refill_budget(&mut self, now: f64) {
        let elapsed = (now - self.last_refill_at).clamp(0.0, 1.0);
        self.tokens = (self.tokens + elapsed * self.bytes_per_second).min(self.burst_bytes);
        self.last_refill_at = now;
    }

    pub fn has_budget(&mut self, now: f64) -> bool {
        self.refill_budget(now);
        self.tokens > 0.0
    }

    pub fn consume_budget(&mut self, bytes: usize, now: f64) -> bool {
        self.refill_budget(now);
        let needed = bytes as f64;
        if self.tokens >= needed || (self.tokens >= self.burst_bytes && needed > self.burst_bytes) {
            self.tokens -= needed;
            true
        } else {
            false
        }
    }
}

/// Stable sort of ready still rects by squared distance from `focus` to the rect centre.
/// With no pointer the caller passes the top centre, so rects come out top to bottom.
pub fn sort_rects_by_focus(rects: &mut [BlockRect], focus: (f64, f64)) {
    rects.sort_by(|lhs, rhs| {
        let dl = rect_focus_distance_sq(lhs, focus);
        let dr = rect_focus_distance_sq(rhs, focus);
        dl.partial_cmp(&dr).unwrap_or(std::cmp::Ordering::Equal)
    });
}

fn rect_focus_distance_sq(rect: &BlockRect, focus: (f64, f64)) -> f64 {
    let cx = f64::from(rect.x) + f64::from(rect.width) / 2.0;
    let cy = f64::from(rect.y) + f64::from(rect.height) / 2.0;
    let dx = cx - focus.0;
    let dy = cy - focus.1;
    dx * dx + dy * dy
}

pub fn dirty_payload(pts_micros: u64, rects: &[BlockRect]) -> Vec<u8> {
    let mut data = Vec::with_capacity(10 + rects.len() * 8);
    data.extend_from_slice(&pts_micros.to_be_bytes());
    data.extend_from_slice(&(rects.len() as u16).to_be_bytes());
    for rect in rects {
        data.extend_from_slice(&(rect.x as u16).to_be_bytes());
        data.extend_from_slice(&(rect.y as u16).to_be_bytes());
        data.extend_from_slice(&(rect.width as u16).to_be_bytes());
        data.extend_from_slice(&(rect.height as u16).to_be_bytes());
    }
    data
}

pub fn still_payload(pts_micros: u64, rect: &BlockRect, png: &[u8]) -> Vec<u8> {
    let mut data = Vec::with_capacity(17 + png.len());
    data.extend_from_slice(&pts_micros.to_be_bytes());
    data.extend_from_slice(&(rect.x as u16).to_be_bytes());
    data.extend_from_slice(&(rect.y as u16).to_be_bytes());
    data.extend_from_slice(&(rect.width as u16).to_be_bytes());
    data.extend_from_slice(&(rect.height as u16).to_be_bytes());
    data.push(1); // format = PNG
    data.extend_from_slice(png);
    data
}

/// Encodes each block rectangle from a BGRA image into an opaque 8-bit sRGB PNG.
pub fn encode_pngs_from_bgra(
    bgra: &[u8],
    stride: usize,
    width: u32,
    height: u32,
    rects: &[BlockRect],
) -> Vec<(BlockRect, Vec<u8>)> {
    encode_pngs_from_bgra_offset(bgra, stride, width, height, 0, 0, rects)
}

/// Encodes each block rectangle from a BGRA sub-image whose top-left pixel is `(origin_x, origin_y)`.
/// Returned rects keep their original canvas coordinates.
pub fn encode_pngs_from_bgra_offset(
    bgra: &[u8],
    stride: usize,
    width: u32,
    height: u32,
    origin_x: u32,
    origin_y: u32,
    rects: &[BlockRect],
) -> Vec<(BlockRect, Vec<u8>)> {
    if rects.is_empty() {
        return Vec::new();
    }
    let encode_one = |rect: BlockRect| -> Option<(BlockRect, Vec<u8>)> {
        let local_rect = BlockRect {
            x: rect.x.checked_sub(origin_x)?,
            y: rect.y.checked_sub(origin_y)?,
            ..rect
        };
        crop_and_encode_png_bgra(bgra, stride, width, height, local_rect).map(|p| (rect, p))
    };
    if rects.len() == 1 {
        return encode_one(rects[0]).into_iter().collect();
    }

    let workers = rects.len().min(4);
    let chunk_size = rects.len().div_ceil(workers);
    let mut results: Vec<Vec<(BlockRect, Vec<u8>)>> = Vec::with_capacity(workers);

    thread::scope(|s| {
        let mut handles = Vec::with_capacity(workers);
        for chunk in rects.chunks(chunk_size) {
            handles.push(s.spawn(move || {
                let mut local = Vec::with_capacity(chunk.len());
                for &rect in chunk {
                    if let Some(pair) = encode_one(rect) {
                        local.push(pair);
                    }
                }
                local
            }));
        }
        for handle in handles {
            if let Ok(local) = handle.join() {
                results.push(local);
            }
        }
    });

    results.into_iter().flatten().collect()
}

pub fn crop_and_encode_png_bgra(
    bgra: &[u8],
    stride: usize,
    img_w: u32,
    img_h: u32,
    rect: BlockRect,
) -> Option<Vec<u8>> {
    if rect.width == 0
        || rect.height == 0
        || rect.x + rect.width > img_w
        || rect.y + rect.height > img_h
    {
        return None;
    }
    let rw = rect.width as usize;
    let rh = rect.height as usize;
    let rx = rect.x as usize;
    let ry = rect.y as usize;
    if stride < (rx + rw) * 4 || bgra.len() < (ry + rh - 1) * stride + (rx + rw) * 4 {
        return None;
    }

    let mut rgb = Vec::with_capacity(rw * rh * 3);
    for row in 0..rh {
        let line_start = (ry + row) * stride + rx * 4;
        let slice = &bgra[line_start..line_start + rw * 4];
        for px in slice.chunks_exact(4) {
            rgb.push(px[2]); // R
            rgb.push(px[1]); // G
            rgb.push(px[0]); // B
        }
    }

    let mut out = Vec::new();
    {
        let mut encoder = png::Encoder::new(&mut out, rect.width, rect.height);
        encoder.set_color(png::ColorType::Rgb);
        encoder.set_depth(png::BitDepth::Eight);
        encoder.set_compression(png::Compression::Fast);
        encoder.set_filter(png::FilterType::Sub);
        let mut writer = encoder.write_header().ok()?;
        writer.write_image_data(&rgb).ok()?;
    }
    Some(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tracker_quiet_epoch_budget_and_png_encoding() {
        let mut tracker = StillTracker::new(2400, 1600, true, 1.0);
        assert_eq!((tracker.cols, tracker.rows), (38, 25));

        let dirty = tracker.mask_for_dirty_rects(&[DirtyRect::new(0, 0, 128, 64)], false);
        tracker.mark_dirty(&dirty, 1.0);
        // Before 200ms, nothing ready.
        assert!(tracker.ready_rects(1.15, 0.2, MAX_STILL_BLOCK_ROWS).is_none());

        // After 200ms, all blocks are quiet (initialized at t=1.0).
        let (rects, epoch) = tracker
            .ready_rects(1.25, 0.2, MAX_STILL_BLOCK_ROWS)
            .expect("ready");
        assert!(!rects.is_empty());
        assert!(rects.iter().all(|r| r.row_end - r.row_start <= MAX_STILL_BLOCK_ROWS));
        let first = rects[0];
        assert!(tracker.can_send_rect(&first, epoch));
        tracker.mark_settled(&first);
        assert!(!tracker.can_send_rect(&first, epoch));
        assert!(tracker.settled_count() > 0);

        // Dirtying a settled block produces DIRTY rects and un-settles it.
        let touch = tracker.mask_for_dirty_rects(&[DirtyRect::new(0, 0, 10, 10)], false);
        tracker.mark_dirty(&touch, 1.3);
        let cleared = tracker.consume_dirty_for_send(&touch).expect("dirty rects");
        assert_eq!(cleared[0].x, 0);
        assert_eq!(cleared[0].y, 0);
        assert_eq!(cleared[0].width, 64);
        assert_eq!(cleared[0].height, 64);
    }

    #[test]
    fn ready_rects_honors_the_row_cap() {
        let mut tracker = StillTracker::new(960, 600, false, 1.0);
        let all = tracker.mask_for_dirty_rects(&[DirtyRect::new(0, 0, 960, 600)], false);
        tracker.mark_dirty(&all, 1.0);
        let (rects, _) = tracker
            .ready_rects(1.5, 0.15, STILL_MAX_BLOCK_ROWS_WIFI)
            .expect("ready");
        assert!(rects.iter().all(|r| r.row_end - r.row_start <= STILL_MAX_BLOCK_ROWS_WIFI));
    }

    #[test]
    fn focus_sort_orders_rects_by_distance_then_top_to_bottom() {
        fn rect(x: u32, y: u32) -> BlockRect {
            BlockRect {
                col_start: (x / BLOCK_SIZE) as usize,
                col_end: (x / BLOCK_SIZE) as usize + 1,
                row_start: (y / BLOCK_SIZE) as usize,
                row_end: (y / BLOCK_SIZE) as usize + 1,
                x,
                y,
                width: BLOCK_SIZE,
                height: BLOCK_SIZE,
            }
        }
        let mut rects = vec![rect(640, 512), rect(128, 0), rect(0, 0), rect(320, 256)];
        sort_rects_by_focus(&mut rects, (96.0, 96.0));
        assert_eq!(
            rects.iter().map(|r| (r.x, r.y)).collect::<Vec<_>>(),
            vec![(128, 0), (0, 0), (320, 256), (640, 512)]
        );

        let mut top_down = vec![rect(0, 256), rect(0, 0), rect(0, 512)];
        sort_rects_by_focus(&mut top_down, (480.0, 0.0));
        assert_eq!(
            top_down.iter().map(|r| r.y).collect::<Vec<_>>(),
            vec![0, 256, 512]
        );
    }

    #[test]
    fn png_encode_preserves_exact_bgra_pixels() {
        let w = 64u32;
        let h = 64u32;
        let mut bgra = vec![0u8; (w * h * 4) as usize];
        for px in bgra.chunks_exact_mut(4) {
            px[0] = 0x33; // B
            px[1] = 0x77; // G
            px[2] = 0xee; // R
            px[3] = 0x80; // A (ignored)
        }
        let rect = BlockRect {
            col_start: 0,
            col_end: 1,
            row_start: 0,
            row_end: 1,
            x: 0,
            y: 0,
            width: 64,
            height: 64,
        };
        let encoded = encode_pngs_from_bgra(&bgra, (w * 4) as usize, w, h, &[rect]);
        assert_eq!(encoded.len(), 1);
        let decoder = png::Decoder::new(&encoded[0].1[..]);
        let mut reader = decoder.read_info().unwrap();
        let mut buf = vec![0; reader.output_buffer_size()];
        let info = reader.next_frame(&mut buf).unwrap();
        assert_eq!((info.width, info.height), (64, 64));
        assert_eq!(&buf[0..3], &[0xee, 0x77, 0x33]);
    }
}
