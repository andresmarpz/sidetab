//! Shared layout pieces: the page measure, cards, rows, pills and notice bands.

use rune::{Color, El, col, el, row, text};
use rune_kit::{Kit, StateColors, Switch};

use crate::state::State;

/// The content column stops here, so a wide window keeps one readable measure.
pub const PAGE_MAX_WIDTH: f32 = 560.0;
pub const PAGE_GUTTER: f32 = 20.0;
pub const CARD_RADIUS: f32 = 10.0;
pub const SCROLL_FADE: f32 = 20.0;

pub fn card(k: &Kit) -> El {
    col()
        .w_full()
        .fill(k.c.bg_base)
        .radius(CARD_RADIUS)
        .border(1.0, k.c.border_base)
}

pub fn hairline(k: &Kit) -> El {
    el().w_full().h(1.0).fill(k.c.border_muted).a11y_hidden()
}

pub fn section(k: &Kit, key: &str, title: &str, card_el: El) -> El {
    col()
        .key(format!("{key}-section"))
        .w_full()
        .gap(8.0)
        .child(
            text(title)
                .key("header")
                .font(k.ty.ui_medium)
                .color(k.c.text_muted)
                .px(4.0)
                .a11y_hidden(),
        )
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

pub fn dot(color: Color) -> El {
    el().size(8.0, 8.0).radius(4.0).fill(color).a11y_hidden()
}

pub fn status_pill(k: &Kit, label: impl Into<String>, bg: Color, fg: Color, dot_color: Option<Color>) -> El {
    let mut pill = row().h(22.0).px(10.0).gap(6.0).center_y().radius(11.0).fill(bg);
    if let Some(color) = dot_color {
        pill = pill.child(el().size(7.0, 7.0).radius(3.5).fill(color).a11y_hidden());
    }
    pill.child(text(label.into()).font(k.ty.small_medium).color(fg))
}

pub fn state_pill(k: &Kit, label: impl Into<String>, colors: StateColors, with_dot: bool) -> El {
    status_pill(k, label, colors.bg, colors.fg, with_dot.then_some(colors.icon))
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
        .corners([0.0, 0.0, 9.0, 9.0])
        .child(
            row()
                .grow(1.0)
                .min_w(0.0)
                .gap(8.0)
                .items_start()
                .child(dot(colors.icon).mt(2.0))
                .child(
                    text(message.to_owned())
                        .key("message")
                        .font(k.ty.small)
                        .color(colors.fg)
                        .wrap()
                        .w_full(),
                ),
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
