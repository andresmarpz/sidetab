//! The incoming pairing card, and the QR pairing sheet.

use rune::{El, TextStyle, col, row, text};
use rune_kit::{Button, ButtonVariant, ControlSize, Dialog, Kit};

use crate::state::{PairRequest, State};

use super::layout::card;

/// The one thing that needs an answer: the tablet's code, and the two answers.
pub fn pairing_card(request: &PairRequest, k: &Kit) -> El {
    card(k)
        .key("pairing-card")
        .border(1.0, k.c.border_focus)
        .child(
            col()
                .w_full()
                .padding(16.0)
                .gap(12.0)
                .child(
                    col()
                        .key("pairing-text")
                        .w_full()
                        .gap(2.0)
                        .child(
                            text(format!("Pair with {}?", request.name))
                                .key("pairing-title")
                                .font(TextStyle { size: 16.0, line_height: 22.0, ..k.ty.body_medium })
                                .color(k.c.text_base)
                                .wrap(),
                        )
                        .child(
                            text("Make sure the tablet shows the same code.")
                                .key("pairing-detail")
                                .font(k.ty.small)
                                .color(k.c.text_muted)
                                .wrap(),
                        ),
                )
                .child(
                    row()
                        .key("pairing-code-well")
                        .w_full()
                        .py(10.0)
                        .px(16.0)
                        .radius(8.0)
                        .fill(k.c.bg_deep)
                        .border(1.0, k.c.border_muted)
                        .justify_center()
                        .child(
                            text(&request.code)
                                .key("pairing-code")
                                .font(TextStyle::new(28.0, 600.0).lh(34.0).features("'tnum' 1").tracking(3.0))
                                .color(k.c.text_base),
                        ),
                )
                .child(
                    row()
                        .key("pairing-actions")
                        .w_full()
                        .gap(8.0)
                        .justify_end()
                        .child(
                            Button::new("Don't pair")
                                .variant(ButtonVariant::Neutral)
                                .control_size(ControlSize::Large)
                                .on_press(|s: &mut State| s.answer_pair(false))
                                .build(k)
                                .key("pair-reject"),
                        )
                        .child(
                            Button::new("Pair")
                                .variant(ButtonVariant::Contrast)
                                .control_size(ControlSize::Large)
                                .on_press(|s: &mut State| s.answer_pair(true))
                                .build(k)
                                .key("pair-accept"),
                        ),
                ),
        )
}

/// The QR sheet, mounted above the window when it is open.
pub fn qr_pair_sheet(s: &State, k: &Kit, layer: &mut Vec<El>) {
    if !s.qr_pair_open {
        return;
    }
    Dialog::new("qr-pair", "Pair a tablet")
        .description("Scan this QR code with the Sidetab app on your tablet.")
        .width(380.0)
        .fit()
        .open(true)
        .on_close(|s: &mut State| s.close_qr_pair())
        .child(qr_pair_body(k))
        .build(k, layer);
}

/// The reserved slot for the QR code itself.
fn qr_pair_body(k: &Kit) -> El {
    col()
        .key("qr-pair-body")
        .w_full()
        .px(16.0)
        .pb(16.0)
        .gap(12.0)
        .items_center()
        .child(
            col()
                .key("qr-pair-slot")
                .size(200.0, 200.0)
                .radius(10.0)
                .fill(k.c.bg_base)
                .border(1.0, k.c.border_base)
                .center()
                .child(text("QR code").font(k.ty.small_medium).color(k.c.text_faint)),
        )
        .child(
            text("Make sure your tablet is on the same Wi-Fi network.")
                .font(k.ty.small)
                .color(k.c.text_muted)
                .wrap(),
        )
}
