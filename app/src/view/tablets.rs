//! The computer's name and the tablets allowed to stream to it.

use rune::{El, col, row, text};
use rune_kit::{Button, ButtonVariant, ControlSize, Kit, TextInput};

use crate::state::{PairedTablet, Presence, State};

use super::layout::{card, dot, hairline, section, setting_row, stacked_row};

pub fn tablets_section(s: &State, k: &Kit) -> El {
    let mut body = card(k).key("tablets-card").child(computer_row(s, k)).child(hairline(k));
    if s.tablets.is_empty() {
        body = body.child(
            col()
                .key("tablets-empty")
                .w_full()
                .px(16.0)
                .py(12.0)
                .gap(2.0)
                .child(
                    text("No tablets paired yet")
                        .key("label")
                        .font(k.ty.body_medium)
                        .color(k.c.text_muted),
                )
                .child(
                    text("Plug in a tablet over USB, or pair over Wi-Fi with a QR code.")
                        .key("detail")
                        .font(k.ty.small)
                        .color(k.c.text_faint)
                        .wrap()
                        .w_full(),
                ),
        );
    } else {
        for (index, tablet) in s.tablets.iter().enumerate() {
            if index > 0 {
                body = body.child(hairline(k));
            }
            body = body.child(tablet_row(s, tablet, k));
        }
    }
    body = body.child(hairline(k)).child(qr_row(k));
    section(k, "tablets", "Tablets", body)
}

fn computer_row(s: &State, k: &Kit) -> El {
    if s.renaming {
        let field = TextInput::new(&s.rename_edit)
            .label("Computer name")
            .width(None)
            .on_edit(|s: &mut State| &mut s.rename_edit)
            .on_submit(|s: &mut State, _| s.commit_rename())
            .build(k)
            .key("computer-name-input");
        let editor = col()
            .w_full()
            .gap(10.0)
            .child(field)
            .child(
                row()
                    .key("rename-actions")
                    .w_full()
                    .gap(8.0)
                    .justify_end()
                    .child(
                        Button::new("Cancel")
                            .variant(ButtonVariant::Ghost)
                            .control_size(ControlSize::Large)
                            .on_press(|s: &mut State| s.cancel_rename())
                            .build(k)
                            .key("rename-cancel"),
                    )
                    .child(
                        Button::new("Save")
                            .variant(ButtonVariant::Contrast)
                            .control_size(ControlSize::Large)
                            .on_press(|s: &mut State| s.commit_rename())
                            .build(k)
                            .key("rename-save"),
                    ),
            );
        return stacked_row(
            k,
            "computer-rename",
            crate::paths::THIS_OS.computer_label(),
            Some("Shown on tablets when pairing."),
            editor,
        );
    }
    let rename = Button::new("Rename")
        .variant(ButtonVariant::Neutral)
        .control_size(ControlSize::Large)
        .on_press(|s: &mut State| s.begin_rename())
        .build(k)
        .key("rename-computer");
    setting_row(
        k,
        "computer-row",
        crate::paths::THIS_OS.computer_label(),
        Some(s.computer_name()),
        rename,
    )
}

fn tablet_row(s: &State, tablet: &PairedTablet, k: &Kit) -> El {
    if s.confirm_forget.as_deref() == Some(tablet.id.as_str()) {
        let id = tablet.id.clone();
        return col()
            .key("forget-confirm")
            .w_full()
            .px(16.0)
            .py(12.0)
            .gap(10.0)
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
            );
    }
    let id = tablet.id.clone();
    let presence_dot = match s.presence(&tablet.id) {
        Some(Presence::Active) => k.c.success.icon,
        _ => k.c.text_faint,
    };
    row()
        .key(format!("tablet-{}", tablet.id))
        .w_full()
        .min_h(52.0)
        .px(16.0)
        .py(8.0)
        .gap(12.0)
        .center_y()
        .justify_between()
        .child(
            row()
                .grow(1.0)
                .min_w(0.0)
                .gap(10.0)
                .center_y()
                .child(dot(presence_dot))
                .child(
                    col()
                        .key("tablet-text")
                        .grow(1.0)
                        .min_w(0.0)
                        .gap(2.0)
                        .child(text(&tablet.name).key("name").font(k.ty.body_medium).color(k.c.text_base).wrap())
                        .child(
                            text(s.tablet_status(tablet))
                                .key("status")
                                .font(k.ty.small)
                                .color(k.c.text_muted)
                                .wrap(),
                        ),
                ),
        )
        .child(
            Button::new("Forget")
                .variant(ButtonVariant::GhostMuted)
                .control_size(ControlSize::Large)
                .on_press(move |s: &mut State| s.ask_to_forget(&id))
                .build(k),
        )
}

fn qr_row(k: &Kit) -> El {
    let button = Button::new("Show QR code")
        .variant(ButtonVariant::Neutral)
        .control_size(ControlSize::Large)
        .on_press(|s: &mut State| s.request_pair_qr())
        .build(k)
        .key("pair-qr-button");
    setting_row(
        k,
        "pair-qr-row",
        "Pair a tablet with a QR code",
        Some("Connect a tablet over Wi-Fi by scanning from the Sidetab app."),
        button,
    )
}
