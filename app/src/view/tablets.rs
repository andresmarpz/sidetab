//! The paired tablets: a section header with Pair tablet…, then a grid of device cards.

use rune::{El, Icon, TextStyle, col, el, row, text};
use rune_kit::{
    Button, ButtonVariant, ControlSize, IconButton, IconButtonVariant, Kit, Menu, MenuItem, Placement,
};

use crate::state::{PairedTablet, Presence, State};

use super::device_art::{Model, Screen, tablet as tablet_art};
use super::layout::{CARD_RADIUS, card, heading};

const CARD_ART: f32 = 116.0;
/// The narrowest a card can be drawn; two fit the default window, one at the minimum.
const CARD_MIN_WIDTH: f32 = 232.0;

/// The more-menu's outlined dots; the kit catalog has no ellipsis.
pub static OUTLINE_DOTS: Icon = Icon {
    name: "sidetab-outline-dots",
    view: 16.0,
    body: r#"<circle cx="3" cy="8" r="1.3" stroke="currentColor" fill="none"/><circle cx="8" cy="8" r="1.3" stroke="currentColor" fill="none"/><circle cx="13" cy="8" r="1.3" stroke="currentColor" fill="none"/>"#,
};

impl State {
    /// Opens the more-menu of one card, or closes it when it is already open.
    pub fn toggle_tablet_menu(&mut self, id: &str) {
        self.tablet_menu =
            if self.tablet_menu.as_deref() == Some(id) { None } else { Some(id.to_owned()) };
    }

    pub fn close_tablet_menu(&mut self) {
        self.tablet_menu = None;
    }
}

pub fn tablets_section(s: &State, k: &Kit) -> El {
    let mut body = col().key("tablets-card").w_full().gap(12.0).child(header(k));
    if s.tablets.is_empty() {
        body = body.child(empty_state(k));
    } else {
        let mut cards: Vec<El> = s
            .tablets
            .iter()
            .enumerate()
            .map(|(index, tablet)| tablet_card(s, index, tablet, k))
            .collect();
        // Keep the second track so one tablet does not stretch across the row.
        if cards.len() % 2 == 1 {
            cards.push(el().a11y_hidden());
        }
        body = body.child(
            col()
                .key("tablets-grid")
                .w_full()
                .auto_fit_columns(CARD_MIN_WIDTH)
                .gap(16.0)
                .children(cards),
        );
    }
    body
}

fn header(k: &Kit) -> El {
    let pair = Button::new("Pair tablet…")
        .variant(ButtonVariant::Neutral)
        .control_size(ControlSize::Regular)
        .on_press(|s: &mut State| s.request_pair_qr())
        .build(k)
        .key("pair-qr-button");
    row()
        .key("tablets-header")
        .w_full()
        .center_y()
        .justify_between()
        .child(heading(k, "tablets", "Tablets"))
        .child(pair)
}

fn empty_state(k: &Kit) -> El {
    col()
        .key("tablets-empty")
        .w_full()
        .h(96.0)
        .radius(CARD_RADIUS)
        .border(1.0, k.c.border_base)
        .border_dash(4.0, 4.0)
        .center()
        .child(
            text("No tablets yet")
                .key("label")
                .font(TextStyle { size: 15.0, line_height: 20.0, ..k.ty.ui_medium })
                .color(k.c.text_base),
        )
}

fn tablet_card(s: &State, index: usize, tablet: &PairedTablet, k: &Kit) -> El {
    if s.confirm_forget.as_deref() == Some(tablet.id.as_str()) {
        return forget_card(tablet, k);
    }
    let active = s.presence(&tablet.id) == Some(Presence::Active);
    let screen = if active { Screen::Lit } else { Screen::Off };
    let model = if active || index.is_multiple_of(2) { Model::Ipad } else { Model::Galaxy };
    let mut footer = row()
        .key("tablet-footer")
        .w_full()
        .gap(8.0)
        .center_y()
        .justify_between()
        .child(status_text(s, tablet, active, k));
    if !active {
        footer = footer.child(
            Button::new("Connect")
                .variant(ButtonVariant::Neutral)
                .control_size(ControlSize::Regular)
                .on_press(|s: &mut State| s.open_on_tablet())
                .build(k)
                .key(format!("tablet-{}-connect", tablet.id)),
        );
    }
    footer = footer.child(menu_trigger(s, tablet, k));

    let mut copy = col()
        .key("tablet-copy")
        .w_full()
        .gap(2.0)
        .child(
            text(tablet.name.clone())
                .key("name")
                .font(k.ty.body_medium)
                .color(k.c.text_base)
                .wrap(),
        );
    if let Some(detail) = tablet_detail(s, tablet) {
        copy = copy.child(
            text(detail)
                .key("detail")
                .font(k.ty.text_xsmall)
                .color(k.c.text_muted)
                .wrap(),
        );
    }
    card(k)
        .key(format!("tablet-{}", tablet.id))
        .padding(16.0)
        .gap(16.0)
        .child(row().key("tablet-art").w_full().justify_center().child(tablet_art(k, CARD_ART, screen, model)))
        .child(copy)
        .child(footer)
}

/// "Model · resolution" when the tablet reports a name besides its model, else the resolution
/// the live client sends. The engine's trust list carries no resolution of its own.
fn tablet_detail(s: &State, tablet: &PairedTablet) -> Option<String> {
    let client = s
        .client
        .as_ref()
        .filter(|client| client.id.as_deref() == Some(tablet.id.as_str()));
    let resolution = client
        .filter(|client| client.width_px > 0 && client.height_px > 0)
        .map(|client| format!("{} × {}", client.width_px, client.height_px));
    let model = client.map(|client| client.device.as_str()).filter(|model| *model != tablet.name);
    match (model, resolution) {
        (Some(model), Some(resolution)) => Some(format!("{model} · {resolution}")),
        (Some(model), None) => Some(model.to_owned()),
        (None, Some(resolution)) => Some(resolution),
        (None, None) => None,
    }
}

fn status_text(s: &State, tablet: &PairedTablet, active: bool, k: &Kit) -> El {
    if active {
        let transport = s
            .client
            .as_ref()
            .filter(|client| client.id.as_deref() == Some(tablet.id.as_str()))
            .map(|client| match client.transport {
                crate::state::Transport::Usb => "USB-C",
                crate::state::Transport::Wifi => "Wi-Fi",
            })
            .unwrap_or("USB-C");
        text(format!("In use · {transport}"))
            .key("status")
            .font(k.ty.ui_medium)
            .color(k.c.text_base)
    } else {
        text(s.tablet_status(tablet))
            .key("status")
            .font(k.ty.ui)
            .color(k.c.text_muted)
    }
}

fn forget_card(tablet: &PairedTablet, k: &Kit) -> El {
    let id = tablet.id.clone();
    card(k)
        .key("forget-confirm")
        .padding(16.0)
        .gap(12.0)
        .child(
            text(format!("Forget {}? The tablet will need to pair again.", tablet.name))
                .key("question")
                .font(k.ty.ui)
                .color(k.c.text_base)
                .wrap()
                .w_full(),
        )
        .child(
            row()
                .key("forget-actions")
                .w_full()
                .gap(8.0)
                .justify_end()
                .child(
                    Button::new("Cancel")
                        .variant(ButtonVariant::Neutral)
                        .control_size(ControlSize::Large)
                        .on_press(|s: &mut State| s.cancel_forget())
                        .build(k)
                        .key("forget-cancel"),
                )
                .child(
                    Button::new("Forget")
                        .variant(ButtonVariant::Danger)
                        .control_size(ControlSize::Large)
                        .on_press(move |s: &mut State| s.forget(&id))
                        .build(k)
                        .key("forget-confirm-button"),
                ),
        )
}

fn menu_trigger(s: &State, tablet: &PairedTablet, k: &Kit) -> El {
    let open = s.tablet_menu.as_deref() == Some(tablet.id.as_str());
    let id = tablet.id.clone();
    let button = IconButton::new(&OUTLINE_DOTS)
        .variant(IconButtonVariant::Neutral)
        .control_size(ControlSize::Regular)
        .label(format!("More for {}", tablet.name))
        .expanded(open)
        .on_press(move |s: &mut State| s.toggle_tablet_menu(&id))
        .build(k)
        .key(format!("tablet-{}-more", tablet.id));
    Menu::new(menu_key(&tablet.id)).trigger(button).open(open).build_trigger(k)
}

fn menu_key(id: &str) -> String {
    format!("tablet-menu-{id}")
}

/// The open tablet menu, mounted at the window root with the page's other overlays.
pub fn tablet_menu_overlay(s: &State, k: &Kit, layer: &mut Vec<El>) {
    let Some(id) = s.tablet_menu.as_deref() else { return };
    let Some(tablet) = s.tablets.iter().find(|tablet| tablet.id == id) else { return };
    let target = tablet.id.clone();
    Menu::new(menu_key(id))
        .label(format!("{} actions", tablet.name))
        .item(MenuItem::new("Forget").danger(true).on_select(move |s: &mut State| {
            s.close_tablet_menu();
            s.ask_to_forget(&target);
        }))
        .on_close(|s: &mut State| s.close_tablet_menu())
        .placement(Placement::BottomEnd)
        .open(true)
        .build_overlay(k, layer);
}


#[cfg(test)]
mod tests {
    use rune::{App, AppSpec, Env, Runtime};

    use crate::state::{PairedTablet, State};

    fn window() -> Runtime<State> {
        let spec = AppSpec::<State>::new("Sidetab", (560.0, 700.0), State::new, crate::build_view);
        let mut rt = App::new(spec).headless_runtime((560.0, 700.0), Env::new(true, 1.0));
        rt.frame(0.0);
        rt
    }

    fn paired(id: &str, name: &str) -> PairedTablet {
        PairedTablet { id: id.into(), name: name.into(), last_seen: None }
    }

    #[test]
    fn the_more_menu_mounts_only_for_the_tablet_it_belongs_to() {
        let mut rt = window();
        rt.update(|state, _| {
            state.tablets = vec![paired("ab12", "TCL TAB A1 Plus"), paired("cd34", "Pixel Tablet")];
        });
        rt.frame(0.0);
        assert!(rt.find("tablet-menu-ab12-menu").is_none(), "the menu starts closed");

        rt.update(|state, _| state.toggle_tablet_menu("ab12"));
        rt.frame(0.0);
        assert!(rt.find("tablet-menu-ab12-menu").is_some(), "the dots open that card's menu");
        assert!(rt.find("tablet-menu-cd34-menu").is_none(), "another card keeps its menu shut");

        rt.update(|state, _| state.toggle_tablet_menu("cd34"));
        rt.frame(0.0);
        assert!(rt.find("tablet-menu-ab12-menu").is_none(), "only one menu is open");
        assert!(rt.find("tablet-menu-cd34-menu").is_some());

        rt.update(|state, _| state.close_tablet_menu());
        rt.frame(0.0);
        assert!(rt.find("tablet-menu-cd34-menu").is_none(), "an outside press closes it");
    }
}
