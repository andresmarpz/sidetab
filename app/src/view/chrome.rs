//! The fixed titlebar above the scrolling page.

use rune::{ChromeInsets, El, Icon, col};
use rune_kit::{IconButton, IconButtonVariant, Kit, WindowTitlebar, glyphs};

use crate::nav::Page;
use crate::state::State;

use super::layout::hairline;

/// The titlebar band the traffic lights sit in; the window draws it itself.
pub const HEADER: f32 = 44.0;

/// The app mark, for screens that show it outside the titlebar.
#[allow(dead_code)]
pub static LOGO: Icon = Icon {
    name: "sidetab-logo",
    view: 16.0,
    body: r#"<rect x="3.5" y="1.5" width="9" height="13" rx="1.75" stroke="currentColor" stroke-width="1.25" fill="none"/><path d="M6.5 12H9.5" stroke="currentColor" stroke-width="1.25" stroke-linecap="round"/>"#,
};

/// The settings cog. The kit's settings glyph is a hexagonal nut, so the app draws its own.
pub static COG: Icon = Icon {
    name: "sidetab-cog",
    view: 24.0,
    body: r#"<path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z" stroke="currentColor" stroke-width="1.5" fill="none"/><circle cx="12" cy="12" r="3" stroke="currentColor" stroke-width="1.5" fill="none"/>"#,
};

impl State {
    pub fn open_settings(&mut self) {
        self.page = Page::Settings;
    }

    pub fn close_settings(&mut self) {
        self.page = Page::Home;
    }
}

pub fn titlebar(s: &State, k: &Kit, insets: ChromeInsets) -> El {
    let mut bar = WindowTitlebar::from_insets(insets)
        .key("header")
        .height(insets.height.max(HEADER))
        .trailing_padding(16.0);
    if s.onboarding.is_none() {
        bar = match s.page {
            Page::Home => bar.title("Sidetab").trailing(
                IconButton::new(&COG)
                    .variant(IconButtonVariant::GhostMuted)
                    .label("Settings")
                    .on_press(|s: &mut State| s.open_settings())
                    .build(k)
                    .key("open-settings"),
            ),
            Page::Settings => bar
                .leading_padding(if insets.leading > 0.0 { 4.0 } else { 12.0 })
                .leading(
                    IconButton::new(&glyphs::CHEVRON_LEFT)
                        .variant(IconButtonVariant::GhostMuted)
                        .label("Back")
                        .on_press(|s: &mut State| s.close_settings())
                        .build(k)
                        .key("close-settings"),
                )
                .title("Settings"),
        };
    }
    col().key("titlebar").w_full().child(bar.build(k)).child(hairline(k))
}
