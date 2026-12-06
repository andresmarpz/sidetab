//! The incoming pairing card, and the QR pairing sheet.

use rune::{El, TextStyle, col, row, text};
use rune_kit::{Button, ButtonVariant, ControlSize, Dialog, Kit};

use crate::state::{PairKind, PairQrState, PairRequest, State};

use super::layout::card;

/// The one thing that needs an answer: the tablet's code, or one click for a USB tablet.
pub fn pairing_card(request: &PairRequest, k: &Kit) -> El {
    let usb = request.kind == PairKind::Usb;
    let detail = match (&request.adb_model, usb) {
        (Some(model), true) => format!("Connected over USB · {model}"),
        (None, true) => "Connected over USB. No tablet is attached through adb — only pair if you just plugged one in."
            .to_owned(),
        _ => "Make sure the tablet shows the same code.".to_owned(),
    };
    let mut body = col().w_full().padding(16.0).gap(12.0).child(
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
            .child(text(detail).key("pairing-detail").font(k.ty.small).color(k.c.text_muted).wrap()),
    );
    if !usb {
        body = body.child(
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
        );
    }
    body = body.child(
        row()
            .key("pairing-actions")
            .w_full()
            .gap(8.0)
            .justify_end()
            .child(
                Button::new(if usb { "Not now" } else { "Don't pair" })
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
    );
    card(k).key("pairing-card").border(1.0, k.c.border_focus).child(body)
}

/// The QR sheet, mounted above the window while a code is being made, shown, or has failed.
pub fn qr_pair_sheet(s: &State, k: &Kit, layer: &mut Vec<El>) {
    // A pairing card (USB one-click or a code) needs an answer, and the modal sheet would cover
    // it; the sheet comes back once the card is answered.
    if matches!(s.pair_qr, PairQrState::Idle) || s.pair_request.is_some() {
        return;
    }
    Dialog::new("qr-pair", "Pair a tablet")
        .description("Open Sidetab on the tablet, tap Scan QR code and point it at this code.")
        .width(380.0)
        .fit()
        .open(true)
        .on_close(|s: &mut State| s.close_pair_qr())
        .child(qr_pair_body(s, k))
        .build(k, layer);
}

/// The code, its countdown, or why there is none, and how to close or replace it.
fn qr_pair_body(s: &State, k: &Kit) -> El {
    let mut body = col().key("pair-qr-card").w_full().px(16.0).pb(16.0).gap(12.0).items_center();
    let mut expired = false;
    match &s.pair_qr {
        PairQrState::Ready(qr) => {
            body = body.child(crate::qr::qr_code(&qr.image, 200.0));
            let secs = s.pair_qr_remaining_secs().unwrap_or(0);
            body = body.child(
                text(format!("Expires in {secs}s"))
                    .key("pair-qr-countdown")
                    .font(k.ty.small)
                    .color(k.c.text_muted),
            );
        }
        PairQrState::Loading | PairQrState::Idle => {
            body = body.child(
                col()
                    .key("qr-pair-slot")
                    .size(200.0, 200.0)
                    .radius(10.0)
                    .fill(k.c.bg_base)
                    .border(1.0, k.c.border_base)
                    .center()
                    .child(text("Making a code…").font(k.ty.small_medium).color(k.c.text_faint)),
            );
        }
        PairQrState::Expired { .. } => {
            expired = true;
            body = body.child(
                text("This code expired.").key("pair-qr-status").font(k.ty.small).color(k.c.text_base).wrap(),
            );
        }
        PairQrState::Error(message) => {
            body = body.child(text(message).key("pair-qr-status").font(k.ty.small).color(k.c.danger.fg).wrap());
        }
    }
    if !expired && !matches!(s.pair_qr, PairQrState::Error(_)) {
        body = body.child(
            text("Make sure your tablet is on the same Wi-Fi network.")
                .font(k.ty.small)
                .color(k.c.text_muted)
                .wrap(),
        );
    }
    let mut actions = row().key("pair-qr-actions").w_full().gap(8.0).justify_end();
    if expired {
        actions = actions.child(
            Button::new("New code")
                .variant(ButtonVariant::Contrast)
                .control_size(ControlSize::Large)
                .on_press(|s: &mut State| s.request_pair_qr())
                .build(k),
        );
    } else {
        actions = actions.child(
            Button::new("Close")
                .variant(ButtonVariant::Neutral)
                .control_size(ControlSize::Large)
                .on_press(|s: &mut State| s.close_pair_qr())
                .build(k),
        );
    }
    body.child(actions)
}
