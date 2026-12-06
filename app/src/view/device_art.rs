//! Detailed device illustrations (tablet, laptop) drawn from plain shapes.
//! STUB from the scaffold: the device-art worker replaces the bodies, keeping these signatures.

use rune::{El, el};
use rune_kit::Kit;

/// What the tablet's screen shows.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Screen {
    /// Streaming: wallpaper, menu bar strip and two windows.
    Lit,
    /// Dark glass with only the reflection.
    Off,
    /// Wallpaper at reduced opacity (the caller may animate it 0.35↔0.8).
    Connecting,
    /// Onboarding stage: a window continues in from the left edge (spanning from the Mac).
    Continues,
}

/// Chassis style, so two paired tablets read as different devices.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Model {
    /// Rounder corners.
    Ipad,
    /// Squarer corners, thinner bezel.
    Galaxy,
}

/// A landscape tablet `width` points wide; height is `width * TABLET_ASPECT`.
pub const TABLET_ASPECT: f32 = 100.0 / 148.0;

pub fn tablet(k: &Kit, width: f32, screen: Screen, model: Model) -> El {
    let _ = (screen, model);
    el().w(width).h(width * TABLET_ASPECT).radius(width * 0.075).fill(k.c.bg_deep).a11y_hidden()
}

/// A laptop whose lid is `lid_width` points wide (lid height = lid_width * 154/240), with its base.
pub fn laptop(k: &Kit, lid_width: f32) -> El {
    el().w(lid_width).h(lid_width * 154.0 / 240.0).radius(10.0).fill(k.c.bg_deep).a11y_hidden()
}
