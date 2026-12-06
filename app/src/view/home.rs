//! Home: the connection hero, the tablet cards and the quick Display settings.

use rune::{El, col, row, text};
use rune_kit::{Kit, SegmentedControl};

use crate::settings::FRAME_RATES;
use crate::state::State;

use super::layout::{card, hairline, section, setting_row};

pub fn sections(s: &State, k: &Kit) -> Vec<El> {
    let mut out = vec![super::status::status_card(s, k)];
    #[cfg(target_os = "macos")]
    if let Some(warning) = super::status::permissions_warning(s, k) {
        out.push(warning);
    }
    out.push(super::tablets::tablets_section(s, k));
    out.push(display_section(s, k));
    out
}

/// Size and Frame rate, the two preferences Home keeps. Everything else lives in Settings.
fn display_section(s: &State, k: &Kit) -> El {
    let caption = super::settings::display_caption(s);
    let size = SegmentedControl::new(
        &["More space", "Balanced", "Larger text", "Largest"],
        Some(s.settings.scale_index()),
    )
    .label("Size")
    .width(None)
    .on_pick(|s: &mut State, index, _| s.set_scale(index))
    .build(k)
    .key("scale-control");
    let frame_rates: Vec<String> = FRAME_RATES.iter().map(u32::to_string).collect();
    let fps = SegmentedControl::new(&frame_rates, Some(s.settings.fps_index()))
        .label("Frame rate")
        .width(Some(200.0))
        .on_pick(|s: &mut State, index, _| s.set_fps(index))
        .build(k)
        .key("fps-control");
    let body = card(k)
        .key("display-card")
        .child(
            col()
                .key("size-row")
                .w_full()
                .px(16.0)
                .py(12.0)
                .gap(10.0)
                .child(
                    row()
                        .key("size-head")
                        .w_full()
                        .center_y()
                        .justify_between()
                        .child(text("Size").font(k.ty.body_medium).color(k.c.text_base))
                        .children(caption.map(|caption| {
                            text(caption)
                                .key("size-caption")
                                .font(k.ty.text_xsmall)
                                .color(k.c.text_muted)
                        })),
                )
                .child(size),
        )
        .child(hairline(k))
        .child(setting_row(k, "fps-row", "Frame rate", Some("120 Hz needs USB"), fps));
    section(k, "display", "Display", body)
}
