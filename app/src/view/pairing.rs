//! The pairing request as a modal dialog, and the QR pairing sheet.

use std::time::Instant;

use rune::{El, TextStyle, col, row, text};
use rune_kit::{Button, ButtonVariant, ControlSize, Dialog, IconButton, IconButtonVariant, Kit};

use crate::state::{PairKind, PairQrState, State};

/// The overlays the page mounts at the window root: any open tablet menu, the pairing request,
/// and the QR sheet.
pub fn qr_pair_sheet(s: &State, k: &Kit, layer: &mut Vec<El>) {
    super::tablets::tablet_menu_overlay(s, k, layer);
    pairing_dialog(s, k, layer);
    qr_sheet(s, k, layer);
}

/// The one thing that needs an answer: the tablet's code, or one click for a USB tablet, in a
/// kit dialog over a scrim.
fn pairing_dialog(s: &State, k: &Kit, layer: &mut Vec<El>) {
    let Some(request) = &s.pair_request else { return };
    let usb = request.kind == PairKind::Usb;
    let title = format!("Pair with {}?", request.name);
    let detail = if usb {
        match &request.adb_model {
            Some(model) => format!("Connected over USB · {model}"),
            None => "Connected over USB. No tablet is attached through adb — only pair if you just plugged one in."
                .to_owned(),
        }
    } else {
        format!("{} on your Wi-Fi. Check the code matches the tablet.", request.name)
    };
    let mut body = col().key("pairing-card").w_full().padding(20.0).gap(16.0).child(
        row()
            .key("pairing-head")
            .w_full()
            .gap(12.0)
            .items_start()
            .child(
                col()
                    .grow(1.0)
                    .min_w(0.0)
                    .gap(4.0)
                    .child(
                        text(title.clone())
                            .key("pairing-title")
                            .font(TextStyle { size: 16.0, line_height: 22.0, ..k.ty.ui_medium })
                            .color(k.c.text_base)
                            .wrap(),
                    )
                    .child(
                        text(detail)
                            .key("pairing-detail")
                            .font(k.ty.ui.lh(20.0))
                            .color(k.c.text_muted)
                            .wrap(),
                    ),
            )
            .child(
                IconButton::new(k.glyph.close)
                    .variant(IconButtonVariant::Ghost)
                    .control_size(ControlSize::Regular)
                    .label("Don't pair")
                    .on_press(|s: &mut State| s.answer_pair(false))
                    .build(k)
                    .key("pairing-close"),
            ),
    );
    if !usb {
        body = body.child(
            col()
                .key("pairing-code-well")
                .w_full()
                .py(20.0)
                .radius(k.radius.xl)
                .fill(k.c.bg_base)
                .border(1.0, k.c.border_muted)
                .center()
                .child(
                    text(&request.code)
                        .key("pairing-code")
                        .font(TextStyle::new(30.0, 600.0).lh(36.0).tracking(4.0).features("'tnum' 1"))
                        .color(k.c.text_base),
                ),
        );
    }
    let secs = request.expires_at.saturating_duration_since(Instant::now()).as_secs();
    body = body
        .child(
            row().key("pairing-expiry-row").w_full().justify_center().child(
                text(format!("Expires in {}:{:02}", secs / 60, secs % 60))
                    .key("pairing-expiry")
                    .font(k.ty.small)
                    .color(k.c.text_muted),
            ),
        )
        .child(
            row()
                .key("pairing-actions")
                .w_full()
                .gap(8.0)
                .justify_end()
                .child(
                    Button::new(if usb { "Not now" } else { "Don't pair" })
                        .variant(ButtonVariant::Ghost)
                        .control_size(ControlSize::Large)
                        .on_press(|s: &mut State| s.answer_pair(false))
                        .build(k)
                        .key("pair-reject"),
                )
                .child(
                    Button::new("Pair")
                        .variant(ButtonVariant::Neutral)
                        .control_size(ControlSize::Large)
                        .on_press(|s: &mut State| s.answer_pair(true))
                        .build(k)
                        .key("pair-accept"),
                ),
        );
    Dialog::new("pairing", title)
        .header(false)
        .width(400.0)
        .fit()
        .open(true)
        .click_outside(false)
        .on_close(|s: &mut State| s.answer_pair(false))
        .child(body)
        .build(k, layer);
}

/// The QR sheet, mounted above the window while a code is being made, shown, or has failed.
fn qr_sheet(s: &State, k: &Kit, layer: &mut Vec<El>) {
    // A pairing request needs an answer, and its dialog would cover the sheet; the sheet comes
    // back once the request is answered.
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
