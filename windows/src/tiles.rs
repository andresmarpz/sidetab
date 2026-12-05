#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DirtyRect {
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
}

impl DirtyRect {
    pub fn new(x: i32, y: i32, width: i32, height: i32) -> Self {
        Self { x, y, width, height }
    }

    pub fn is_empty(&self) -> bool {
        self.width <= 0 || self.height <= 0
    }

    pub fn clip(&self, max_w: i32, max_h: i32) -> Option<Self> {
        let x0 = self.x.max(0);
        let y0 = self.y.max(0);
        let x1 = (self.x.saturating_add(self.width)).min(max_w);
        let y1 = (self.y.saturating_add(self.height)).min(max_h);
        if x1 > x0 && y1 > y0 {
            Some(Self {
                x: x0,
                y: y0,
                width: x1 - x0,
                height: y1 - y0,
            })
        } else {
            None
        }
    }

    pub fn expanded(&self, pad: i32) -> Self {
        Self {
            x: self.x.saturating_sub(pad),
            y: self.y.saturating_sub(pad),
            width: self.width.saturating_add(pad * 2),
            height: self.height.saturating_add(pad * 2),
        }
    }

    pub fn intersects(&self, other: &Self) -> bool {
        if self.is_empty() || other.is_empty() {
            return false;
        }
        let ax1 = self.x.saturating_add(self.width);
        let ay1 = self.y.saturating_add(self.height);
        let bx1 = other.x.saturating_add(other.width);
        let by1 = other.y.saturating_add(other.height);
        self.x < bx1 && ax1 > other.x && self.y < by1 && ay1 > other.y
    }

    pub fn scale_to(&self, src_w: u32, src_h: u32, dst_w: u32, dst_h: u32) -> Option<Self> {
        if src_w == 0 || src_h == 0 || dst_w == 0 || dst_h == 0 || self.is_empty() {
            return None;
        }
        if src_w == dst_w && src_h == dst_h {
            return self.clip(dst_w as i32, dst_h as i32);
        }
        let sx = dst_w as f64 / src_w as f64;
        let sy = dst_h as f64 / src_h as f64;
        let x0 = (self.x as f64 * sx).floor() as i32;
        let y0 = (self.y as f64 * sy).floor() as i32;
        let x1 = ((self.x + self.width) as f64 * sx).ceil() as i32;
        let y1 = ((self.y + self.height) as f64 * sy).ceil() as i32;
        Self::new(x0, y0, x1 - x0, y1 - y0).clip(dst_w as i32, dst_h as i32)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TileGrid {
    pub width: u32,
    pub height: u32,
    pub tiles_x: u32,
    pub tiles_y: u32,
    pub tile_width: u32,
    pub tile_height: u32,
}

impl TileGrid {
    pub fn new(width: u32, height: u32, tiles_x: u32, tiles_y: u32) -> Option<Self> {
        if tiles_x == 0
            || tiles_y == 0
            || tiles_x * tiles_y > 8
            || width <= 1
            || height <= 1
            || width % tiles_x != 0
            || height % tiles_y != 0
        {
            return None;
        }
        let tile_width = width / tiles_x;
        let tile_height = height / tiles_y;
        if tile_width % 2 != 0 || tile_height % 2 != 0 {
            return None;
        }
        Some(Self {
            width,
            height,
            tiles_x,
            tiles_y,
            tile_width,
            tile_height,
        })
    }

    pub fn tile_count(&self) -> usize {
        (self.tiles_x * self.tiles_y) as usize
    }

    pub fn full_mask(&self) -> u8 {
        ((1u16 << self.tile_count()) - 1) as u8
    }

    pub fn tile_rect(&self, index: usize) -> DirtyRect {
        let col = (index as u32) % self.tiles_x;
        let row = (index as u32) / self.tiles_x;
        DirtyRect {
            x: (col * self.tile_width) as i32,
            y: (row * self.tile_height) as i32,
            width: self.tile_width as i32,
            height: self.tile_height as i32,
        }
    }

    /// Mirrors Mac `TileCutter.mask(forDirtyRects:)` (2px expansion around each valid dirty rect).
    pub fn mask_for_dirty_rects(&self, rects: &[DirtyRect]) -> u8 {
        let valid: Vec<DirtyRect> = rects
            .iter()
            .filter(|r| !r.is_empty())
            .map(|r| r.expanded(2))
            .collect();
        if valid.is_empty() {
            return self.full_mask();
        }
        let mut mask: u8 = 0;
        for index in 0..self.tile_count() {
            let tile = self.tile_rect(index);
            if valid.iter().any(|r| r.intersects(&tile)) {
                mask |= 1u8 << index;
            }
        }
        if mask == 0 {
            self.full_mask()
        } else {
            mask
        }
    }

    /// Cuts one tile's BGRA pixels out of a full-frame BGRA buffer.
    pub fn cut_bgra_tile(&self, src: &[u8], src_stride: usize, index: usize, dst: &mut Vec<u8>) {
        let rect = self.tile_rect(index);
        let tw = rect.width as usize;
        let th = rect.height as usize;
        let row_bytes = tw * 4;
        dst.clear();
        dst.resize(row_bytes * th, 0);
        let x_off = (rect.x as usize) * 4;
        for y in 0..th {
            let src_start = (rect.y as usize + y) * src_stride + x_off;
            let dst_start = y * row_bytes;
            dst[dst_start..dst_start + row_bytes]
                .copy_from_slice(&src[src_start..src_start + row_bytes]);
        }
    }

    /// Cuts one tile's tightly-packed NV12 buffer from a full-frame tightly-packed NV12 buffer.
    pub fn cut_nv12_tile(&self, src: &[u8], index: usize, dst: &mut Vec<u8>) {
        let rect = self.tile_rect(index);
        let fw = self.width as usize;
        let fh = self.height as usize;
        let tw = rect.width as usize;
        let th = rect.height as usize;
        let x = rect.x as usize;
        let y = rect.y as usize;

        let y_size = tw * th;
        let uv_size = tw * (th / 2);
        dst.clear();
        dst.resize(y_size + uv_size, 0);

        for row in 0..th {
            let s = (y + row) * fw + x;
            let d = row * tw;
            dst[d..d + tw].copy_from_slice(&src[s..s + tw]);
        }
        let src_uv_base = fw * fh;
        let dst_uv_base = y_size;
        for row in 0..(th / 2) {
            let s = src_uv_base + (y / 2 + row) * fw + x;
            let d = dst_uv_base + row * tw;
            dst[d..d + tw].copy_from_slice(&src[s..s + tw]);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dirty_mask_hits_only_touched_tiles_with_2px_border() {
        let grid = TileGrid::new(2400, 1600, 2, 2).unwrap();
        assert_eq!(grid.full_mask(), 0x0f);
        assert_eq!(grid.mask_for_dirty_rects(&[]), 0x0f);
        assert_eq!(
            grid.mask_for_dirty_rects(&[DirtyRect::new(10, 10, 100, 100)]),
            0x01
        );
        // Right at seam x=1199 -> expanded by 2 touches tile 0 and tile 1.
        assert_eq!(
            grid.mask_for_dirty_rects(&[DirtyRect::new(1190, 10, 10, 10)]),
            0x03
        );
        assert_eq!(
            grid.mask_for_dirty_rects(&[DirtyRect::new(1300, 900, 50, 50)]),
            0x08
        );
    }

    #[test]
    fn nv12_tile_cut_extracts_exact_subregion() {
        let grid = TileGrid::new(4, 4, 2, 2).unwrap();
        // Y: 4x4 (0..16), UV: 4x2 (100..108)
        let mut src = Vec::new();
        for i in 0u8..16 {
            src.push(i);
        }
        for i in 0u8..8 {
            src.push(100 + i);
        }
        let mut out = Vec::new();
        // Bottom-right tile (index 3): x=2, y=2, 2x2
        grid.cut_nv12_tile(&src, 3, &mut out);
        assert_eq!(out, vec![10, 11, 14, 15, 106, 107]);
    }
}
