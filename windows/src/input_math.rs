use crate::platform::DisplayGeometry;

pub const WHEEL_DELTA: i32 = 120;
const PIXELS_PER_NOTCH: f64 = 48.0;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct VirtualDesktop {
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
}

/// Maps normalized tablet coordinates `(x, y)` in `0.0..=1.0` onto Windows
/// `MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK` `0..=65535` space for `mon`.
/// Uses the same edge clamping as the Mac engine (`Input.swift`).
pub fn map_to_virtual_desktop(
    mon: &DisplayGeometry,
    desk: VirtualDesktop,
    x: f32,
    y: f32,
) -> Option<(i32, i32)> {
    if !x.is_finite()
        || !y.is_finite()
        || mon.pixel_width == 0
        || mon.pixel_height == 0
        || desk.width <= 0
        || desk.height <= 0
    {
        return None;
    }
    let nx = (x as f64).clamp(0.0, 1.0);
    let ny = (y as f64).clamp(0.0, 1.0);
    let max_px_x = mon.x as f64 + (mon.pixel_width.saturating_sub(1)) as f64;
    let max_px_y = mon.y as f64 + (mon.pixel_height.saturating_sub(1)) as f64;
    let px = (mon.x as f64 + nx * mon.pixel_width as f64).min(max_px_x);
    let py = (mon.y as f64 + ny * mon.pixel_height as f64).min(max_px_y);

    let abs_x = (((px - desk.x as f64 + 0.5) * 65536.0) / desk.width as f64)
        .floor()
        .clamp(0.0, 65535.0) as i32;
    let abs_y = (((py - desk.y as f64 + 0.5) * 65536.0) / desk.height as f64)
        .floor()
        .clamp(0.0, 65535.0) as i32;
    Some((abs_x, abs_y))
}

#[derive(Debug, Default)]
pub struct ScrollAccumulator {
    rem_x: f64,
    rem_y: f64,
}

impl ScrollAccumulator {
    /// Converts video-pixel scroll deltas (positive = content moves down/right, natural scroll)
    /// into integer Windows wheel deltas (`120` per notch), keeping fractional remainders.
    /// Returns `(hwheel_delta, wheel_delta)`.
    pub fn accumulate(&mut self, dx: f32, dy: f32, display_height: u32, video_height: u32) -> (i32, i32) {
        if !dx.is_finite() || !dy.is_finite() || display_height == 0 || video_height == 0 {
            return (0, 0);
        }
        let scale = display_height as f64 / video_height as f64;
        // Vertical: Windows WHEEL positive scrolls up -> content moves down (matches positive dy).
        // Horizontal: Windows HWHEEL positive scrolls right -> content moves left (negate dx).
        let wheel_y = (dy as f64 * scale / PIXELS_PER_NOTCH) * WHEEL_DELTA as f64 + self.rem_y;
        let wheel_x = (-dx as f64 * scale / PIXELS_PER_NOTCH) * WHEEL_DELTA as f64 + self.rem_x;

        let iy = wheel_y.trunc() as i32;
        let ix = wheel_x.trunc() as i32;
        self.rem_y = wheel_y - iy as f64;
        self.rem_x = wheel_x - ix as f64;
        (ix, iy)
    }

    pub fn reset(&mut self) {
        self.rem_x = 0.0;
        self.rem_y = 0.0;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn maps_negative_left_monitor_corners_correctly() {
        let mon = DisplayGeometry {
            display_id: 2,
            device_name: r"\\.\DISPLAY2".into(),
            x: -2400,
            y: 0,
            pixel_width: 2400,
            pixel_height: 1600,
            scale: 2.0,
        };
        // Virtual desktop spans [-2400..1920) = width 4320, height 1600.
        let desk = VirtualDesktop {
            x: -2400,
            y: 0,
            width: 4320,
            height: 1600,
        };
        let (x0, y0) = map_to_virtual_desktop(&mon, desk, 0.0, 0.0).unwrap();
        assert!(x0 < 20 && y0 < 50);

        let (x1, y1) = map_to_virtual_desktop(&mon, desk, 1.0, 1.0).unwrap();
        // Right edge of left monitor is around 2399 / 4320 * 65536 ≈ 36400.
        assert!((x1 - 36400).abs() < 30);
        assert!(y1 > 65450 && y1 <= 65535);
    }

    #[test]
    fn scroll_accumulator_preserves_small_fractions() {
        let mut acc = ScrollAccumulator::default();
        let mut total_y = 0;
        for _ in 0..48 {
            let (_, wy) = acc.accumulate(0.0, 1.0, 1600, 1600);
            total_y += wy;
        }
        assert_eq!(total_y, WHEEL_DELTA);
    }
}
