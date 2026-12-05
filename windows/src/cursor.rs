use crate::tiles::DirtyRect;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CursorShapeKind {
    Monochrome,
    Color,
    MaskedColor,
}

#[derive(Debug, Clone)]
pub struct CursorShape {
    pub kind: CursorShapeKind,
    pub width: u32,
    pub height: u32,
    pub pitch: u32,
    pub data: Vec<u8>,
}

impl CursorShape {
    pub fn visible_height(&self) -> u32 {
        match self.kind {
            CursorShapeKind::Monochrome => self.height / 2,
            CursorShapeKind::Color | CursorShapeKind::MaskedColor => self.height,
        }
    }
}

#[derive(Debug, Default)]
pub struct CursorState {
    pub shape: Option<CursorShape>,
    pub visible: bool,
    pub x: i32,
    pub y: i32,
    last_drawn_rect: Option<DirtyRect>,
}

impl CursorState {
    pub fn current_rect(&self, frame_w: u32, frame_h: u32) -> Option<DirtyRect> {
        if !self.visible {
            return None;
        }
        let shape = self.shape.as_ref()?;
        let h = shape.visible_height();
        if shape.width == 0 || h == 0 {
            return None;
        }
        DirtyRect::new(self.x, self.y, shape.width as i32, h as i32)
            .clip(frame_w as i32, frame_h as i32)
    }

    /// Updates cursor dirty rects when cursor moved, toggled visibility, or changed shape.
    pub fn take_dirty_rects(&mut self, frame_w: u32, frame_h: u32, shape_changed: bool) -> Vec<DirtyRect> {
        let now_rect = self.current_rect(frame_w, frame_h);
        let mut out = Vec::new();
        if shape_changed || now_rect != self.last_drawn_rect {
            if let Some(prev) = self.last_drawn_rect {
                out.push(prev);
            }
            if let Some(curr) = now_rect {
                out.push(curr);
            }
            self.last_drawn_rect = now_rect;
        }
        out
    }

    pub fn last_drawn_rect(&self) -> Option<DirtyRect> {
        self.last_drawn_rect
    }
}

/// Composites `shape` at `(pos_x, pos_y)` into a BGRA frame buffer `(frame_w x frame_h)`.
/// `buf_origin_x`, `buf_origin_y` allow compositing into a cropped sub-buffer (e.g. a small
/// cursor staging patch read back from the GPU).
pub fn composite_cursor_bgra(
    dst: &mut [u8],
    dst_stride: usize,
    buf_origin_x: i32,
    buf_origin_y: i32,
    buf_w: u32,
    buf_h: u32,
    shape: &CursorShape,
    pos_x: i32,
    pos_y: i32,
) {
    let vis_h = shape.visible_height();
    if shape.width == 0 || vis_h == 0 || buf_w == 0 || buf_h == 0 {
        return;
    }
    let pitch = shape.pitch as usize;

    for sy in 0..vis_h as i32 {
        let fy = pos_y + sy;
        let dy = fy - buf_origin_y;
        if dy < 0 || dy >= buf_h as i32 {
            continue;
        }
        for sx in 0..shape.width as i32 {
            let fx = pos_x + sx;
            let dx = fx - buf_origin_x;
            if dx < 0 || dx >= buf_w as i32 {
                continue;
            }
            let dst_idx = (dy as usize) * dst_stride + (dx as usize) * 4;
            if dst_idx + 4 > dst.len() {
                continue;
            }

            match shape.kind {
                CursorShapeKind::Monochrome => {
                    let byte_col = (sx as usize) / 8;
                    let mask = 0x80u8 >> ((sx as usize) & 7);
                    let and_off = (sy as usize) * pitch + byte_col;
                    let xor_off = ((sy as usize) + vis_h as usize) * pitch + byte_col;
                    if xor_off >= shape.data.len() {
                        continue;
                    }
                    let and_bit = (shape.data[and_off] & mask) != 0;
                    let xor_bit = (shape.data[xor_off] & mask) != 0;
                    match (and_bit, xor_bit) {
                        (false, false) => {
                            dst[dst_idx] = 0;
                            dst[dst_idx + 1] = 0;
                            dst[dst_idx + 2] = 0;
                            dst[dst_idx + 3] = 255;
                        }
                        (false, true) => {
                            dst[dst_idx] = 255;
                            dst[dst_idx + 1] = 255;
                            dst[dst_idx + 2] = 255;
                            dst[dst_idx + 3] = 255;
                        }
                        (true, false) => {}
                        (true, true) => {
                            dst[dst_idx] = 255 - dst[dst_idx];
                            dst[dst_idx + 1] = 255 - dst[dst_idx + 1];
                            dst[dst_idx + 2] = 255 - dst[dst_idx + 2];
                            dst[dst_idx + 3] = 255;
                        }
                    }
                }
                CursorShapeKind::Color => {
                    let src_idx = (sy as usize) * pitch + (sx as usize) * 4;
                    if src_idx + 4 > shape.data.len() {
                        continue;
                    }
                    let sb = shape.data[src_idx] as u32;
                    let sg = shape.data[src_idx + 1] as u32;
                    let sr = shape.data[src_idx + 2] as u32;
                    let sa = shape.data[src_idx + 3] as u32;
                    if sa == 0 {
                        continue;
                    }
                    if sa == 255 {
                        dst[dst_idx] = sb as u8;
                        dst[dst_idx + 1] = sg as u8;
                        dst[dst_idx + 2] = sr as u8;
                        dst[dst_idx + 3] = 255;
                    } else {
                        let inv = 255 - sa;
                        dst[dst_idx] = ((sb * sa + dst[dst_idx] as u32 * inv + 127) / 255) as u8;
                        dst[dst_idx + 1] =
                            ((sg * sa + dst[dst_idx + 1] as u32 * inv + 127) / 255) as u8;
                        dst[dst_idx + 2] =
                            ((sr * sa + dst[dst_idx + 2] as u32 * inv + 127) / 255) as u8;
                        dst[dst_idx + 3] = 255;
                    }
                }
                CursorShapeKind::MaskedColor => {
                    let src_idx = (sy as usize) * pitch + (sx as usize) * 4;
                    if src_idx + 4 > shape.data.len() {
                        continue;
                    }
                    let sb = shape.data[src_idx];
                    let sg = shape.data[src_idx + 1];
                    let sr = shape.data[src_idx + 2];
                    let mask = shape.data[src_idx + 3];
                    if mask == 0 {
                        dst[dst_idx] = sb;
                        dst[dst_idx + 1] = sg;
                        dst[dst_idx + 2] = sr;
                        dst[dst_idx + 3] = 255;
                    } else {
                        dst[dst_idx] ^= sb;
                        dst[dst_idx + 1] ^= sg;
                        dst[dst_idx + 2] ^= sr;
                        dst[dst_idx + 3] = 255;
                    }
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn monochrome_cursor_all_four_cases() {
        // 4x1 cursor:
        // px0: AND=0 XOR=0 -> black
        // px1: AND=0 XOR=1 -> white
        // px2: AND=1 XOR=0 -> transparent
        // px3: AND=1 XOR=1 -> invert
        let shape = CursorShape {
            kind: CursorShapeKind::Monochrome,
            width: 4,
            height: 2, // 2 * 1
            pitch: 1,
            data: vec![0b0011_0000, 0b0101_0000],
        };
        let mut bg = vec![100u8; 4 * 4];
        composite_cursor_bgra(&mut bg, 16, 0, 0, 4, 1, &shape, 0, 0);
        assert_eq!(&bg[0..3], &[0, 0, 0]);
        assert_eq!(&bg[4..7], &[255, 255, 255]);
        assert_eq!(&bg[8..11], &[100, 100, 100]);
        assert_eq!(&bg[12..15], &[155, 155, 155]);
    }

    #[test]
    fn color_and_masked_color_cursors() {
        let color = CursorShape {
            kind: CursorShapeKind::Color,
            width: 1,
            height: 1,
            pitch: 4,
            data: vec![200, 0, 100, 128],
        };
        let mut bg = vec![0, 100, 0, 255];
        composite_cursor_bgra(&mut bg, 4, 0, 0, 1, 1, &color, 0, 0);
        assert!((bg[0] as i32 - 100).abs() <= 2);
        assert!((bg[1] as i32 - 50).abs() <= 2);
        assert!((bg[2] as i32 - 50).abs() <= 2);

        let masked = CursorShape {
            kind: CursorShapeKind::MaskedColor,
            width: 2,
            height: 1,
            pitch: 8,
            data: vec![10, 20, 30, 0x00, 0xff, 0x00, 0x0f, 0xff],
        };
        let mut bg2 = vec![0, 0, 0, 255, 0x0f, 0x55, 0xf0, 255];
        composite_cursor_bgra(&mut bg2, 8, 0, 0, 2, 1, &masked, 0, 0);
        assert_eq!(&bg2[0..3], &[10, 20, 30]);
        assert_eq!(&bg2[4..7], &[0xf0, 0x55, 0xff]);
    }

    #[test]
    fn cursor_dirty_rects_track_old_and_new() {
        let mut state = CursorState::default();
        state.shape = Some(CursorShape {
            kind: CursorShapeKind::Color,
            width: 32,
            height: 32,
            pitch: 128,
            data: vec![0; 32 * 128],
        });
        state.visible = true;
        state.x = 100;
        state.y = 200;
        let d1 = state.take_dirty_rects(1920, 1080, true);
        assert_eq!(d1, vec![DirtyRect::new(100, 200, 32, 32)]);

        state.x = 300;
        state.y = 400;
        let d2 = state.take_dirty_rects(1920, 1080, false);
        assert_eq!(
            d2,
            vec![
                DirtyRect::new(100, 200, 32, 32),
                DirtyRect::new(300, 400, 32, 32)
            ]
        );

        state.visible = false;
        let d3 = state.take_dirty_rects(1920, 1080, false);
        assert_eq!(d3, vec![DirtyRect::new(300, 400, 32, 32)]);
    }
}
