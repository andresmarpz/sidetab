/// Converts a BGRA (8-bit per channel) image to tightly packed NV12 (BT.709 video range).
/// `width` and `height` must be even.
pub fn bgra_to_nv12(bgra: &[u8], stride: usize, width: u32, height: u32, dst: &mut Vec<u8>) {
    let w = width as usize;
    let h = height as usize;
    let y_len = w * h;
    let uv_len = w * (h / 2);
    dst.resize(y_len + uv_len, 0);

    let (y_plane, uv_plane) = dst.split_at_mut(y_len);

    // BT.709 studio-range fixed-point coefficients (>> 8):
    // Y  = (( 47*R + 157*G +  16*B + 128) >> 8) + 16
    // Cb = ((-26*R -  87*G + 112*B + 128) >> 8) + 128
    // Cr = ((112*R - 102*G -  10*B + 128) >> 8) + 128
    for row in (0..h).step_by(2) {
        let row0 = &bgra[row * stride..row * stride + w * 4];
        let row1 = &bgra[(row + 1) * stride..(row + 1) * stride + w * 4];
        let (y0_out, y1_out) = y_plane[row * w..(row + 2) * w].split_at_mut(w);
        let uv_out = &mut uv_plane[(row / 2) * w..(row / 2 + 1) * w];

        for col in (0..w).step_by(2) {
            let i0 = col * 4;
            let i1 = i0 + 4;

            let (b00, g00, r00) = (row0[i0] as i32, row0[i0 + 1] as i32, row0[i0 + 2] as i32);
            let (b01, g01, r01) = (row0[i1] as i32, row0[i1 + 1] as i32, row0[i1 + 2] as i32);
            let (b10, g10, r10) = (row1[i0] as i32, row1[i0 + 1] as i32, row1[i0 + 2] as i32);
            let (b11, g11, r11) = (row1[i1] as i32, row1[i1 + 1] as i32, row1[i1 + 2] as i32);

            y0_out[col] = (((47 * r00 + 157 * g00 + 16 * b00 + 128) >> 8) + 16).clamp(16, 235) as u8;
            y0_out[col + 1] =
                (((47 * r01 + 157 * g01 + 16 * b01 + 128) >> 8) + 16).clamp(16, 235) as u8;
            y1_out[col] = (((47 * r10 + 157 * g10 + 16 * b10 + 128) >> 8) + 16).clamp(16, 235) as u8;
            y1_out[col + 1] =
                (((47 * r11 + 157 * g11 + 16 * b11 + 128) >> 8) + 16).clamp(16, 235) as u8;

            let r_avg = (r00 + r01 + r10 + r11 + 2) >> 2;
            let g_avg = (g00 + g01 + g10 + g11 + 2) >> 2;
            let b_avg = (b00 + b01 + b10 + b11 + 2) >> 2;

            let u = (((-26 * r_avg - 87 * g_avg + 112 * b_avg + 128) >> 8) + 128).clamp(16, 240);
            let v = (((112 * r_avg - 102 * g_avg - 10 * b_avg + 128) >> 8) + 128).clamp(16, 240);
            uv_out[col] = u as u8;
            uv_out[col + 1] = v as u8;
        }
    }
}

/// Converts a cropped BGRA region `(x, y, tile_w, tile_h)` directly into tightly packed NV12.
pub fn bgra_region_to_nv12(
    bgra: &[u8],
    stride: usize,
    x: u32,
    y: u32,
    tile_w: u32,
    tile_h: u32,
    dst: &mut Vec<u8>,
) {
    let w = tile_w as usize;
    let h = tile_h as usize;
    let ox = x as usize;
    let oy = y as usize;
    let y_len = w * h;
    let uv_len = w * (h / 2);
    dst.resize(y_len + uv_len, 0);

    let (y_plane, uv_plane) = dst.split_at_mut(y_len);
    for row in (0..h).step_by(2) {
        let base0 = (oy + row) * stride + ox * 4;
        let base1 = (oy + row + 1) * stride + ox * 4;
        let row0 = &bgra[base0..base0 + w * 4];
        let row1 = &bgra[base1..base1 + w * 4];
        let (y0_out, y1_out) = y_plane[row * w..(row + 2) * w].split_at_mut(w);
        let uv_out = &mut uv_plane[(row / 2) * w..(row / 2 + 1) * w];

        for col in (0..w).step_by(2) {
            let i0 = col * 4;
            let i1 = i0 + 4;
            let (b00, g00, r00) = (row0[i0] as i32, row0[i0 + 1] as i32, row0[i0 + 2] as i32);
            let (b01, g01, r01) = (row0[i1] as i32, row0[i1 + 1] as i32, row0[i1 + 2] as i32);
            let (b10, g10, r10) = (row1[i0] as i32, row1[i0 + 1] as i32, row1[i0 + 2] as i32);
            let (b11, g11, r11) = (row1[i1] as i32, row1[i1 + 1] as i32, row1[i1 + 2] as i32);

            y0_out[col] = (((47 * r00 + 157 * g00 + 16 * b00 + 128) >> 8) + 16).clamp(16, 235) as u8;
            y0_out[col + 1] =
                (((47 * r01 + 157 * g01 + 16 * b01 + 128) >> 8) + 16).clamp(16, 235) as u8;
            y1_out[col] = (((47 * r10 + 157 * g10 + 16 * b10 + 128) >> 8) + 16).clamp(16, 235) as u8;
            y1_out[col + 1] =
                (((47 * r11 + 157 * g11 + 16 * b11 + 128) >> 8) + 16).clamp(16, 235) as u8;

            let r_avg = (r00 + r01 + r10 + r11 + 2) >> 2;
            let g_avg = (g00 + g01 + g10 + g11 + 2) >> 2;
            let b_avg = (b00 + b01 + b10 + b11 + 2) >> 2;

            let u = (((-26 * r_avg - 87 * g_avg + 112 * b_avg + 128) >> 8) + 128).clamp(16, 240);
            let v = (((112 * r_avg - 102 * g_avg - 10 * b_avg + 128) >> 8) + 128).clamp(16, 240);
            uv_out[col] = u as u8;
            uv_out[col + 1] = v as u8;
        }
    }
}

/// Bilinear resize of BGRA buffer used only on the CPU fallback path when capture size != stream size.
pub fn resize_bgra(
    src: &[u8],
    src_stride: usize,
    src_w: u32,
    src_h: u32,
    dst_w: u32,
    dst_h: u32,
) -> Vec<u8> {
    if src_w == dst_w && src_h == dst_h && src_stride == (src_w as usize) * 4 {
        return src[..(src_w * src_h * 4) as usize].to_vec();
    }
    let mut dst = vec![0u8; (dst_w * dst_h * 4) as usize];
    let sw = src_w as usize;
    let sh = src_h as usize;
    let dw = dst_w as usize;
    let dh = dst_h as usize;
    for y in 0..dh {
        let sy = ((y as f64 + 0.5) * sh as f64 / dh as f64 - 0.5).clamp(0.0, (sh - 1) as f64);
        let y0 = sy.floor() as usize;
        let y1 = (y0 + 1).min(sh - 1);
        let fy = sy - y0 as f64;
        for x in 0..dw {
            let sx = ((x as f64 + 0.5) * sw as f64 / dw as f64 - 0.5).clamp(0.0, (sw - 1) as f64);
            let x0 = sx.floor() as usize;
            let x1 = (x0 + 1).min(sw - 1);
            let fx = sx - x0 as f64;
            let i00 = y0 * src_stride + x0 * 4;
            let i10 = y0 * src_stride + x1 * 4;
            let i01 = y1 * src_stride + x0 * 4;
            let i11 = y1 * src_stride + x1 * 4;
            let out = (y * dw + x) * 4;
            for c in 0..4 {
                let top = src[i00 + c] as f64 * (1.0 - fx) + src[i10 + c] as f64 * fx;
                let bot = src[i01 + c] as f64 * (1.0 - fx) + src[i11 + c] as f64 * fx;
                dst[out + c] = (top * (1.0 - fy) + bot * fy).round().clamp(0.0, 255.0) as u8;
            }
        }
    }
    dst
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn white_and_black_bgra_convert_to_studio_nv12() {
        let white = vec![255u8; 4 * 4 * 4];
        let mut nv12 = Vec::new();
        bgra_to_nv12(&white, 16, 4, 4, &mut nv12);
        assert_eq!(nv12.len(), 24);
        assert!(nv12[..16].iter().all(|&y| (234..=236).contains(&y)));
        assert!(nv12[16..].iter().all(|&c| (126..=130).contains(&c)));

        let black = vec![0u8; 4 * 4 * 4];
        bgra_to_nv12(&black, 16, 4, 4, &mut nv12);
        assert!(nv12[..16].iter().all(|&y| y == 16));
        assert!(nv12[16..].iter().all(|&c| c == 128));
    }
}
