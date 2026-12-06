//! Shared layout pieces: the page measure, raised cards, rows, headings and notice bands.

use rune::{El, TextStyle, col, el, row, text};
use rune_kit::{Kit, StateColors, Switch};

use crate::state::State;

/// The content column stops here, so a wide window keeps one readable measure.
pub const PAGE_MAX_WIDTH: f32 = 560.0;
pub const PAGE_GUTTER: f32 = 20.0;
pub const CARD_RADIUS: f32 = 12.0;
pub const SCROLL_FADE: f32 = 20.0;

/// A raised page surface: the kit's card fill, rounded, with a hairline ring and a soft shadow
/// in both appearances, so it never blends into the page behind it.
pub fn card(k: &Kit) -> El {
    k.elevate(
        col().w_full().fill(k.c.bg_base).radius(CARD_RADIUS),
        &k.elevation.raised,
    )
}

pub fn hairline(k: &Kit) -> El {
    el().w_full().h(1.0).fill(k.c.border_muted).a11y_hidden()
}

/// A section's caption above its card, in the muted medium weight the v2 pages use.
pub fn heading(k: &Kit, key: &str, title: &str) -> El {
    text(title.to_owned())
        .key(format!("{key}-header"))
        .font(TextStyle { size: 15.0, line_height: 20.0, ..k.ty.ui_medium })
        .color(k.c.text_muted)
        .px(8.0)
        .a11y_hidden()
}

pub fn section(k: &Kit, key: &str, title: &str, card_el: El) -> El {
    col()
        .key(format!("{key}-section"))
        .w_full()
        .gap(12.0)
        .child(heading(k, key, title))
        .child(card_el)
}

pub fn setting_row(k: &Kit, key: &str, label: &str, description: Option<&str>, control: El) -> El {
    row()
        .key(key.to_owned())
        .w_full()
        .min_h(52.0)
        .px(16.0)
        .py(8.0)
        .gap(16.0)
        .center_y()
        .justify_between()
        .child(copy(k, label, description))
        .child(control)
}

pub fn stacked_row(k: &Kit, key: &str, label: &str, description: Option<&str>, control: El) -> El {
    col()
        .key(key.to_owned())
        .w_full()
        .px(16.0)
        .py(12.0)
        .gap(10.0)
        .child(copy(k, label, description))
        .child(control)
}

pub fn copy(k: &Kit, label: &str, description: Option<&str>) -> El {
    let mut copy = col().gap(2.0).grow(1.0).min_w(0.0).child(
        text(label.to_owned())
            .font(k.ty.body_medium)
            .color(k.c.text_base),
    );
    if let Some(description) = description {
        copy = copy.child(
            text(description.to_owned())
                .wrap()
                .w_full()
                .font(k.ty.small)
                .color(k.c.text_muted),
        );
    }
    copy
}

pub fn toggle_row(
    k: &Kit,
    key: &'static str,
    label: &str,
    description: Option<&str>,
    on: bool,
    flip: fn(&mut State),
) -> El {
    let switch = Switch::new(on)
        .label(label.to_owned())
        .hide_label()
        .on_toggle(flip)
        .build(&switch_kit(k))
        .key(format!("{key}-switch"));
    setting_row(k, key, label, description, switch)
}

/// A tinted band along the bottom of a card: one message, and an action when there is one.
pub fn notice_band(k: &Kit, key: &str, colors: StateColors, message: &str, action: Option<El>) -> El {
    let mut band = row()
        .key(key.to_owned())
        .w_full()
        .px(16.0)
        .py(10.0)
        .gap(12.0)
        .center_y()
        .justify_between()
        .fill(colors.bg)
        .corners([0.0, 0.0, CARD_RADIUS, CARD_RADIUS])
        .child(
            text(message.to_owned())
                .key("message")
                .font(k.ty.small)
                .color(colors.fg)
                .wrap()
                .w_full()
                .grow(1.0)
                .min_w(0.0),
        );
    if let Some(action) = action {
        band = band.child(action);
    }
    band
}

/// The kit switches build with. In the light neutral theme the off track (`layer_04`) is pure
/// white, the same as the card, so an off switch shows only its knob; borrow the translucent
/// control-off grey instead.
pub fn switch_kit(k: &Kit) -> Kit {
    let mut kit = k.clone();
    if !kit.dark {
        kit.c.layer_04 = kit.c.layer_03;
    }
    kit
}
