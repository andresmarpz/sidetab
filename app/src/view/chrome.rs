//! The fixed titlebar above the scrolling page.

use rune::{ChromeInsets, El, Icon, col, row, text};
use rune_kit::Kit;

use super::layout::hairline;

/// The titlebar band the traffic lights sit in; the window draws it itself.
pub const HEADER: f32 = 44.0;

pub static LOGO: Icon = Icon {
    name: "sidetab-logo",
    view: 16.0,
    body: r#"<rect x="3.5" y="1.5" width="9" height="13" rx="1.75" stroke="currentColor" stroke-width="1.25" fill="none"/><path d="M6.5 12H9.5" stroke="currentColor" stroke-width="1.25" stroke-linecap="round"/>"#,
};

pub fn titlebar(_s: &crate::state::State, k: &Kit, insets: ChromeInsets) -> El {
    let start = if insets.leading > 0.0 {
        insets.leading + 12.0
    } else {
        16.0
    };
    col()
        .key("titlebar")
        .w_full()
        .child(
            row()
                .key("header")
                .h(insets.height.max(HEADER))
                .w_full()
                .pl(start)
                .pr(insets.trailing + 16.0)
                .gap(8.0)
                .center_y()
                .window_drag()
                .child(rune::icon(&LOGO, 16.0).color(k.c.text_base).a11y_hidden())
                .child(text("Sidetab").key("app-title").font(k.ty.ui_medium).color(k.c.text_base)),
        )
        .child(hairline(k))
}
