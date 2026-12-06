//! The status card, its notice band, and the permissions and driver attention cards.

use rune::{El, TextStyle, col, row, text};
use rune_kit::{Button, ButtonVariant, ControlSize, Kit};

use crate::state::{Client, EngineState, State, Tablet, Transport};

use super::layout::{card, hairline, notice_band, section, setting_row, state_pill, status_pill};

/// The signed Virtual Display Driver release page, when the engine sends no URL of its own.
const DRIVER_URL: &str = "https://github.com/VirtualDrivers/Virtual-Display-Driver/releases";

#[cfg(target_os = "macos")]
const SCREEN_RECORDING: &str = "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture";
#[cfg(target_os = "macos")]
const ACCESSIBILITY: &str = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility";

pub fn status_card(s: &State, k: &Kit) -> El {
    let mut card = card(k).key("status-card");
    if matches!(s.engine, EngineState::Failed(_)) {
        card = card.border(1.0, k.c.danger.border);
    }
    card = card.child(status_head(s, k));
    let bands = notices(s, k);
    let last = bands.len().saturating_sub(1);
    for (i, band) in bands.into_iter().enumerate() {
        // Only the bottom band rounds its corners into the card's.
        let band = if i < last { band.corners([0.0; 4]) } else { band };
        card = card.child(hairline(k)).child(band);
    }
    card
}

/// An engine problem outranks the client in the copy, as it always has: a client can still be
/// set for a moment after the engine fails.
fn live_client(s: &State) -> Option<&Client> {
    s.client.as_ref().filter(|_| matches!(s.engine, EngineState::Ready | EngineState::Starting))
}

fn status_head(s: &State, k: &Kit) -> El {
    let mut top = row()
        .key("status-title-row")
        .w_full()
        .gap(12.0)
        .center_y()
        .justify_between()
        .child(status_pill_for(s, k).key("status-pill"));
    if s.client.is_some() {
        top = top.child(
            Button::new("Disconnect")
                .variant(ButtonVariant::Neutral)
                .control_size(ControlSize::Large)
                .on_press(|s: &mut State| s.disconnect())
                .build(k)
                .key("disconnect-button"),
        );
    } else if tablet_attached(s) {
        top = top.child(
            Button::new("Open on tablet")
                .variant(ButtonVariant::Neutral)
                .control_size(ControlSize::Large)
                .on_press(|s: &mut State| s.open_on_tablet())
                .build(k)
                .key("open-on-tablet-button"),
        );
    }
    col()
        .key("status-head")
        .w_full()
        .padding(16.0)
        .gap(10.0)
        .child(top)
        .child(status_text(s, k))
}

fn status_pill_for(s: &State, k: &Kit) -> El {
    if let Some(client) = live_client(s) {
        return state_pill(k, format!("Connected · {}", client.transport.label()), k.c.success, true);
    }
    match &s.engine {
        EngineState::Failed(reason) => state_pill(k, reason_title(reason), k.c.danger, true),
        EngineState::Cooling { retry_in, .. } => state_pill(k, format!("Retrying in {retry_in}s"), k.c.warning, true),
        EngineState::Missing => state_pill(k, "Engine not found", k.c.warning, true),
        EngineState::Starting => {
            status_pill(k, "Starting engine…", k.c.layer_02, k.c.text_muted, Some(k.c.text_faint))
        }
        EngineState::Ready => {
            status_pill(k, "Waiting for tablet", k.c.layer_02, k.c.text_muted, Some(k.c.text_faint))
        }
    }
}

fn status_text(s: &State, k: &Kit) -> El {
    let mut body = col().key("status-text").w_full().gap(3.0);
    if let Some(client) = live_client(s) {
        body = body.child(
            text(device_name(&client.device))
                .key("status-title")
                .font(TextStyle { size: 17.0, line_height: 22.0, ..k.ty.body_medium })
                .color(k.c.text_base)
                .wrap(),
        );
        if client.stream_width_px > 0 && client.stream_height_px > 0 {
            let mut mode = format!("{} × {}", client.stream_width_px, client.stream_height_px);
            if client.fps > 0 {
                mode.push_str(&format!(" · {} Hz", client.fps));
            }
            body = body.child(
                text(mode)
                    .key("status-detail")
                    .font(k.ty.ui.features("'tnum' 1"))
                    .color(k.c.text_muted),
            );
        }
        return body.child(
            text(stats_line(s, client))
                .key("status-stats")
                .font(k.ty.small.features("'tnum' 1"))
                .color(k.c.text_faint),
        );
    }
    let (title, detail) = idle_copy(s);
    body = body.child(text(title).key("status-title").font(k.ty.body_medium).color(k.c.text_base).wrap());
    if let Some(detail) = detail {
        body = body
            .child(text(detail).key("status-detail").font(k.ty.small).color(k.c.text_muted).wrap());
    }
    body
}

fn idle_copy(s: &State) -> (&'static str, Option<String>) {
    match &s.engine {
        EngineState::Cooling { reason, .. } => (
            "Engine keeps stopping",
            Some(reason.clone().unwrap_or_else(|| "It exits right after it starts.".into())),
        ),
        EngineState::Failed(_) => ("Reopen Sidetab to try again.", None),
        EngineState::Missing => (
            "Sidetab engine is missing.",
            Some(
                if cfg!(target_os = "windows") {
                    "Reinstall Sidetab."
                } else {
                    "Run scripts/build-mac.sh, then reopen Sidetab."
                }
                .to_owned(),
            ),
        ),
        EngineState::Starting => (
            "Sidetab is setting up.",
            Some("Waiting for the local display service to become ready.".to_owned()),
        ),
        EngineState::Ready => (
            "No tablet connected",
            Some("Plug in a tablet over USB, or open Sidetab on a paired tablet over Wi-Fi.".to_owned()),
        ),
    }
}

/// "60 fps · 11.2 Mbps · 3.8 ms" while the picture moves, "Idle · 3.8 ms" while it is still.
fn stats_line(s: &State, client: &Client) -> String {
    let rtt = s.stats.map_or_else(|| "— ms".to_owned(), |stats| format!("{:.1} ms", stats.rtt_ms));
    match s.stats {
        Some(stats) if stats.fps >= 2.0 => format!("{:.0} fps · {:.1} Mbps · {rtt}", stats.fps, stats.mbps),
        Some(_) => format!("Idle · {rtt}"),
        None if client.fps > 0 => format!("{} fps · {rtt}", client.fps),
        None => rtt,
    }
}

/// The highest-priority notice, plus `last_error` underneath when something else outranks it,
/// so a failed install or an engine exit reason is never hidden.
fn notices(s: &State, k: &Kit) -> Vec<El> {
    let mut bands: Vec<El> = notice(s, k).into_iter().collect();
    let shown_reason = match &s.engine {
        EngineState::Failed(reason) => Some(reason.as_str()),
        _ => None,
    };
    if let Some(error) = s.last_error.as_deref()
        && !bands.is_empty()
        && shown_reason != Some(error)
    {
        bands.push(notice_band(k, "last-error", k.c.danger, error, None));
    }
    if let Some(hint) = airdrop_hint(s, k) {
        bands.push(hint);
    }
    bands
}

/// AirDrop set to Everyone stalls a Wi-Fi stream (its AWDL radio hops off channel), so suggest a
/// narrower setting, but only while a tablet is on Wi-Fi: USB is unaffected.
fn airdrop_hint(s: &State, k: &Kit) -> Option<El> {
    let client = live_client(s)?;
    (s.airdrop_everyone && client.transport == Transport::Wifi).then(|| {
        notice_band(
            k,
            "airdrop-hint",
            k.c.info,
            "AirDrop is set to Everyone, which can stutter Wi-Fi streaming. Set it to Contacts Only or No One.",
            None,
        )
    })
}

/// The single highest-priority thing the status card has to say besides the pill.
fn notice(s: &State, k: &Kit) -> Option<El> {
    if let EngineState::Failed(reason) = &s.engine {
        return Some(notice_band(k, "notice", k.c.danger, reason, None));
    }
    if s.no_engine_response {
        return Some(notice_band(
            k,
            "notice",
            k.c.warning,
            "No response from the engine — it may be restarting.",
            None,
        ));
    }
    if let Some((message, _)) = &s.pair_note {
        return Some(notice_band(k, "notice", k.c.success, message, None));
    }
    if let Some(band) = tablet_notice(s, k) {
        return Some(band);
    }
    if let Some(message) = &s.usb_notice {
        return Some(notice_band(k, "notice", k.c.warning, message, None));
    }
    s.last_error
        .as_deref()
        .map(|error| notice_band(k, "last-error", k.c.danger, error, None))
}

fn tablet_notice(s: &State, k: &Kit) -> Option<El> {
    match &s.tablet {
        Tablet::Unauthorized => Some(notice_band(
            k,
            "notice",
            k.c.warning,
            "USB debugging not authorized — accept the prompt on the tablet.",
            None,
        )),
        Tablet::Offline => Some(notice_band(
            k,
            "notice",
            k.c.warning,
            "Tablet offline — unplug the cable and plug it back in.",
            None,
        )),
        Tablet::NoAdb => Some(notice_band(
            k,
            "notice",
            k.c.warning,
            "adb not found — install the Android platform tools, or set ADB.",
            None,
        )),
        Tablet::Found { installing: true, .. } => {
            Some(notice_band(k, "notice", k.c.info, "Installing the tablet app…", None))
        }
        Tablet::Found { installed: false, .. } if s.apk.is_some() => Some(notice_band(
            k,
            "notice",
            k.c.warning,
            "Tablet app is not installed on this device.",
            Some(
                Button::new("Install")
                    .variant(ButtonVariant::Neutral)
                    .control_size(ControlSize::Regular)
                    .on_press(|s: &mut State| s.install_tablet_app())
                    .build(k)
                    .key("notice-install"),
            ),
        )),
        Tablet::Found { installed: false, .. } => Some(notice_band(
            k,
            "notice",
            k.c.warning,
            "No tablet app bundled — build it with scripts/build-android.sh.",
            None,
        )),
        _ => None,
    }
}

fn tablet_attached(s: &State) -> bool {
    matches!(s.tablet, Tablet::Found { installed: true, installing: false, .. })
        && !matches!(s.engine, EngineState::Failed(_) | EngineState::Missing)
}

/// The marketing name for model numbers Android reports, where Sidetab knows it.
fn device_name(reported: &str) -> String {
    if reported.contains("9445X") {
        return "TCL TAB A1 Plus".to_owned();
    }
    reported.to_owned()
}

fn reason_title(reason: &str) -> &'static str {
    if reason.starts_with("Could not start") {
        "Engine not runnable"
    } else if reason.starts_with("Engine stopped") {
        "Engine stopped"
    } else {
        "Engine problem"
    }
}

#[cfg(target_os = "macos")]
pub fn permissions_section(s: &State, k: &Kit) -> Option<El> {
    let permissions = s.permissions.filter(|permissions| permissions.missing())?;
    let mut body = card(k).key("permissions-card").border(1.0, k.c.warning.border);
    let mut first = true;
    if !permissions.screen_recording {
        body = body.child(permission_row(
            k,
            "permission-screen-recording",
            "Screen Recording",
            "Required to capture this Mac's display.",
            SCREEN_RECORDING,
        ));
        first = false;
    }
    if !permissions.accessibility {
        if !first {
            body = body.child(hairline(k));
        }
        body = body.child(permission_row(
            k,
            "permission-accessibility",
            "Accessibility",
            "Required to move the pointer from the tablet.",
            ACCESSIBILITY,
        ));
    }
    Some(section(k, "permissions", "Permissions", body))
}

#[cfg(target_os = "macos")]
fn permission_row(k: &Kit, key: &str, label: &str, detail: &str, pane: &'static str) -> El {
    let button = Button::new("Open Settings…")
        .variant(ButtonVariant::Neutral)
        .control_size(ControlSize::Large)
        .on_press(move |_: &mut State| crate::state::open_privacy_pane(pane))
        .build(k);
    setting_row(k, key, label, Some(detail), button)
}

pub fn driver_section(s: &State, k: &Kit) -> Option<El> {
    let driver = s.driver.as_ref().filter(|driver| !driver.installed)?;
    let url = driver.url.clone().unwrap_or_else(|| DRIVER_URL.to_owned());
    let button = Button::new("Get driver")
        .variant(ButtonVariant::Contrast)
        .control_size(ControlSize::Large)
        .on_press(move |_: &mut State| crate::state::open_url(&url))
        .build(k)
        .key("get-driver-button");
    let body = card(k)
        .key("driver-notice")
        .border(1.0, k.c.warning.border)
        .child(setting_row(
            k,
            "driver-row",
            "Virtual Display Driver required",
            Some("Windows needs this driver to add a virtual screen for your tablet."),
            button,
        ));
    Some(section(k, "driver", "Display driver", body))
}
