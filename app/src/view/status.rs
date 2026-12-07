//! The connection hero, its notices, the driver hero and the permissions warning.

use rune::{El, TextStyle, col, el, icon, row, text};
use rune_kit::{
    Button, ButtonVariant, ControlSize, IconButton, IconButtonVariant, Kit, Spinner, glyphs,
};

use crate::settings::Position;
use crate::state::{Client, EngineState, PairedTablet, Presence, State, Tablet};

use super::device_art::{Model, Screen, tablet as tablet_art};
use super::layout::{card, hairline, notice_band};

/// The signed Virtual Display Driver release page, when the engine sends no URL of its own.
const DRIVER_URL: &str = "https://github.com/VirtualDrivers/Virtual-Display-Driver/releases";
/// The hero's device art is this wide; its height follows the tablet aspect.
const HERO_ART: f32 = 148.0;

#[cfg(target_os = "macos")]
const SCREEN_RECORDING: &str = "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture";
#[cfg(target_os = "macos")]
const ACCESSIBILITY: &str = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility";

pub fn status_card(s: &State, k: &Kit) -> El {
    if let Some(hero) = driver_hero(s, k) {
        return hero;
    }
    let mut card = card(k).key("status-card").child(hero_head(s, k));
    if engine_failed(s) {
        if let Some(reason) = failure_reason(s) {
            card = card.child(row().key("status-error-row").w_full().px(20.0).child(error_well(k, reason)));
        }
        card = card.child(meta_row(s, k));
    } else if let Some(client) = live_client(s) {
        card = card.child(stats_row(s, client, k));
    } else if let Some(action) = hero_action(s, k) {
        card = card.child(action_row(action));
    }
    if let Some(hint) = airdrop_hint(s, k) {
        card = card.child(hairline(k)).child(hint);
    }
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

fn engine_failed(s: &State) -> bool {
    matches!(s.engine, EngineState::Failed(_) | EngineState::Cooling { .. })
}

fn failure_reason(s: &State) -> Option<&str> {
    match &s.engine {
        EngineState::Failed(reason) => Some(reason),
        EngineState::Cooling { reason, .. } => reason.as_deref().or(s.last_error.as_deref()),
        _ => None,
    }
}

/// The tablet an engine reports as connected but not yet streaming.
fn connecting_tablet(s: &State) -> Option<&PairedTablet> {
    s.tablets.iter().find(|tablet| s.presence(&tablet.id) == Some(Presence::Standby))
}

fn hero_head(s: &State, k: &Kit) -> El {
    row()
        .key("status-head")
        .w_full()
        .padding(20.0)
        .gap(24.0)
        .items_center()
        .child(tablet_art(k, HERO_ART, hero_screen(s), Model::Ipad))
        .child(
            col()
                .key("hero-copy")
                .grow(1.0)
                .min_w(0.0)
                .gap(2.0)
                .child(state_label(s, k))
                .child(
                    text(hero_title(s))
                        .key("status-title")
                        .font(TextStyle { size: 22.0, line_height: 28.0, ..k.ty.ui_medium })
                        .color(k.c.text_base)
                        .wrap(),
                )
                .children(hero_detail(s, k)),
        )
}

fn hero_screen(s: &State) -> Screen {
    if live_client(s).is_some() {
        Screen::Lit
    } else if connecting_tablet(s).is_some() {
        Screen::Connecting
    } else {
        Screen::Off
    }
}

fn state_label(s: &State, k: &Kit) -> El {
    let mut label = row().key("status-label-row").gap(6.0).center_y();
    let (message, color, spinner, warning) = if live_client(s).is_some() {
        let transport = match live_client(s).map(|client| client.transport) {
            Some(crate::state::Transport::Wifi) => "Wi-Fi",
            _ => "USB-C",
        };
        (format!("Streaming over {transport}"), k.c.text_muted, false, false)
    } else if engine_failed(s) {
        ("Couldn't start".to_owned(), k.c.danger.fg, false, true)
    } else if connecting_tablet(s).is_some() {
        ("Connecting…".to_owned(), k.c.text_muted, true, false)
    } else {
        match &s.engine {
            EngineState::Starting => ("Starting…".to_owned(), k.c.text_muted, true, false),
            EngineState::Missing => ("Engine missing".to_owned(), k.c.warning.fg, false, true),
            _ => ("Ready".to_owned(), k.c.text_muted, false, false),
        }
    };
    if spinner {
        label = label.child(Spinner::new().size(14.0).color(color).build(k));
    }
    if warning {
        label = label.child(icon(&glyphs::WARNING, 14.0).color(color).a11y_hidden());
    }
    label.child(text(message).key("status-label").font(k.ty.text_xsmall_medium).color(color))
}

fn hero_title(s: &State) -> String {
    if let Some(client) = live_client(s) {
        return streaming_name(s, client);
    }
    if engine_failed(s) {
        return "Display stopped".to_owned();
    }
    if let Some(tablet) = connecting_tablet(s) {
        return tablet.name.clone();
    }
    match &s.engine {
        EngineState::Starting => "Setting up Sidetab".to_owned(),
        EngineState::Missing => "Sidetab engine is missing".to_owned(),
        _ => "No tablet connected".to_owned(),
    }
}

/// The tablet's own name when the trust list has one besides its model.
fn streaming_name(s: &State, client: &Client) -> String {
    let model = device_name(&client.device);
    let paired = client
        .id
        .as_deref()
        .and_then(|id| s.tablets.iter().find(|tablet| tablet.id == id))
        .map(|tablet| tablet.name.as_str());
    match paired {
        Some(name) if name != model => name.to_owned(),
        _ => model,
    }
}

/// "Model · right of this Mac", or just the side when the name already is the model.
fn streaming_detail(s: &State, client: &Client) -> String {
    let model = device_name(&client.device);
    let side = side_of_mac(s);
    if streaming_name(s, client) == model {
        capitalize(side)
    } else {
        format!("{model} · {side}")
    }
}

fn hero_detail(s: &State, k: &Kit) -> Option<El> {
    let detail = if let Some(client) = live_client(s) {
        Some(streaming_detail(s, client))
    } else if connecting_tablet(s).is_some() {
        Some(capitalize(side_of_mac(s)))
    } else if engine_failed(s) {
        None
    } else {
        match &s.engine {
            EngineState::Starting => Some("Waiting for the local display service.".to_owned()),
            EngineState::Missing => Some(
                if cfg!(target_os = "windows") {
                    "Reinstall Sidetab."
                } else {
                    "Run scripts/build-mac.sh, then reopen Sidetab."
                }
                .to_owned(),
            ),
            _ => Some("Plug one in, or open Sidetab on the tablet.".to_owned()),
        }
    }?;
    Some(
        text(detail)
            .key("status-detail")
            .font(k.ty.body)
            .color(k.c.text_muted)
            .wrap()
            .w_full(),
    )
}

fn capitalize(s: &str) -> String {
    let mut chars = s.chars();
    match chars.next() {
        Some(first) => first.to_uppercase().collect::<String>() + chars.as_str(),
        None => String::new(),
    }
}

/// "right of this Mac", from the Position setting; the engine sits the display on the right
/// unless told otherwise.
fn side_of_mac(s: &State) -> &'static str {
    match s.settings.position {
        Position::Left => "left of this Mac",
        _ => "right of this Mac",
    }
}

/// The row of resolution, frame rate and latency, with Disconnect on the right.
fn stats_row(s: &State, client: &Client, k: &Kit) -> El {
    let (width, height) = if client.stream_width_px > 0 && client.stream_height_px > 0 {
        (client.stream_width_px, client.stream_height_px)
    } else {
        (client.width_px, client.height_px)
    };
    let resolution = if width > 0 { format!("{width} × {height}") } else { "—".to_owned() };
    let refresh = if client.fps > 0 { format!("{} Hz", client.fps) } else { "Refresh".to_owned() };
    let fps = match s.stats {
        Some(stats) if stats.fps >= 2.0 => format!("{:.0} fps", stats.fps),
        _ if client.fps > 0 => format!("{} fps", client.fps),
        _ => "— fps".to_owned(),
    };
    let mbps = s.stats.map_or_else(|| "— Mbps".to_owned(), |stats| format!("{:.0} Mbps", stats.mbps));
    let latency =
        s.stats.map_or_else(|| "— ms".to_owned(), |stats| format!("{:.1} ms", stats.rtt_ms));
    row()
        .key("status-stats")
        .w_full()
        .px(20.0)
        .pb(20.0)
        .gap(28.0)
        .center_y()
        .child(stat(k, "stat-resolution", resolution, refresh))
        .child(stat(k, "stat-fps", fps, mbps))
        .child(stat(k, "stat-latency", latency, "Latency".to_owned()))
        .child(el().grow(1.0))
        .child(disconnect_button(k))
}

fn stat(k: &Kit, key: &str, value: String, label: String) -> El {
    col()
        .key(key)
        .gap(2.0)
        .child(
            text(value)
                .font(k.ty.body_medium.lh(18.0).features("'tnum' 1"))
                .color(k.c.text_base),
        )
        .child(
            text(label)
                .font(k.ty.text_xsmall.features("'tnum' 1"))
                .color(k.c.text_muted),
        )
}

/// The primary action, right-aligned on its own row for the states that have no stats.
fn action_row(action: El) -> El {
    row().key("status-actions").w_full().px(20.0).pb(20.0).justify_end().child(action)
}

fn hero_action(s: &State, k: &Kit) -> Option<El> {
    if s.client.is_some() {
        return Some(disconnect_button(k));
    }
    if connecting_tablet(s).is_some() {
        return Some(
            Button::new("Cancel")
                .variant(ButtonVariant::Neutral)
                .control_size(ControlSize::Large)
                .on_press(|s: &mut State| s.disconnect())
                .build(k)
                .key("cancel-button"),
        );
    }
    match &s.engine {
        EngineState::Ready => Some(
            Button::new("Show QR code")
                .variant(ButtonVariant::Neutral)
                .control_size(ControlSize::Large)
                .on_press(|s: &mut State| s.request_pair_qr())
                .build(k)
                .key("show-qr-button"),
        ),
        _ => None,
    }
}

fn disconnect_button(k: &Kit) -> El {
    Button::new("Disconnect")
        .variant(ButtonVariant::Neutral)
        .control_size(ControlSize::Large)
        .on_press(|s: &mut State| s.disconnect())
        .build(k)
        .key("disconnect-button")
}

/// A stopped engine: the exit reason in a mono well with Copy, and how the app goes on.
fn error_well(k: &Kit, reason: &str) -> El {
    let copy = reason.to_owned();
    row()
        .key("status-error")
        .w_full()
        .px(14.0)
        .py(10.0)
        .gap(8.0)
        .center_y()
        .radius(k.radius.lg)
        .fill(k.c.bg_deep)
        .border(1.0, k.c.border_muted)
        .child(
            text(reason.to_owned())
                .key("status-error-text")
                .font(k.ty.mono)
                .color(k.c.text_muted)
                .wrap()
                .grow(1.0)
                .min_w(0.0),
        )
        .child(
            IconButton::new(k.glyph.copy)
                .variant(IconButtonVariant::GhostMuted)
                .control_size(ControlSize::Regular)
                .label("Copy error")
                .on_press_tx(move |_: &mut State, tx| tx.copy(copy.clone()))
                .build(k)
                .key("status-copy"),
        )
}

fn meta_row(s: &State, k: &Kit) -> El {
    let meta = match &s.engine {
        EngineState::Cooling { retry_in, .. } => format!("Retrying in {retry_in} s"),
        _ => "Retrying…".to_owned(),
    };
    let mut row = row()
        .key("status-meta")
        .w_full()
        .px(20.0)
        .pb(20.0)
        .gap(16.0)
        .center_y()
        .justify_between()
        .child(text(meta).font(k.ty.ui).color(k.c.text_muted));
    if let Some(action) = hero_action(s, k) {
        row = row.child(action);
    }
    row
}

/// AirDrop set to Everyone stalls a Wi-Fi stream (its AWDL radio hops off channel), so suggest a
/// narrower setting, but only while a tablet is on Wi-Fi: USB is unaffected.
fn airdrop_hint(s: &State, k: &Kit) -> Option<El> {
    let client = live_client(s)?;
    (s.airdrop_everyone && client.transport == crate::state::Transport::Wifi).then(|| {
        row()
            .key("airdrop-hint")
            .w_full()
            .px(20.0)
            .py(12.0)
            .gap(8.0)
            .center_y()
            .child(icon(&glyphs::INFO, 14.0).color(k.c.text_muted).a11y_hidden())
            .child(
                text("Set AirDrop to Contacts Only to avoid stutter.")
                    .key("message")
                    .font(k.ty.ui)
                    .color(k.c.text_muted)
                    .wrap(),
            )
    })
}

/// The highest-priority notice, plus `last_error` underneath when something else outranks it,
/// so a failed install or an engine exit reason is never hidden.
fn notices(s: &State, k: &Kit) -> Vec<El> {
    let mut bands: Vec<El> = notice(s, k).into_iter().collect();
    // The hero's error well counts as a visible reason, so a different last error still shows.
    let well = failure_reason(s);
    let occupied = !bands.is_empty() || well.is_some();
    if let Some(error) = s.last_error.as_deref()
        && occupied
        && well != Some(error)
    {
        bands.push(notice_band(k, "last-error", k.c.danger, error, None));
    }
    bands
}

/// The single highest-priority thing the status card has to say besides the hero copy. The
/// engine's exit reason is the hero's error well, not a band.
fn notice(s: &State, k: &Kit) -> Option<El> {
    if engine_failed(s) {
        return None;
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

/// The marketing name for model numbers Android reports, where Sidetab knows it.
fn device_name(reported: &str) -> String {
    if reported.contains("9445X") {
        return "TCL TAB A1 Plus".to_owned();
    }
    reported.to_owned()
}

/// Windows without the virtual display driver: the hero says so and offers the driver, since no
/// tablet can show anything until it is installed.
fn driver_hero(s: &State, k: &Kit) -> Option<El> {
    let driver = s.driver.as_ref().filter(|driver| !driver.installed)?;
    let url = driver.url.clone().unwrap_or_else(|| DRIVER_URL.to_owned());
    let button = Button::new("Get driver")
        .variant(ButtonVariant::Neutral)
        .control_size(ControlSize::Large)
        .on_press(move |_: &mut State| crate::state::open_url(&url))
        .build(k)
        .key("get-driver-button");
    Some(
        card(k)
            .key("driver-notice")
            .padding(20.0)
            .gap(20.0)
            .child(
                row()
                    .key("driver-head")
                    .w_full()
                    .gap(24.0)
                    .items_center()
                    .child(tablet_art(k, HERO_ART, Screen::Off, Model::Ipad))
                    .child(
                        col()
                            .grow(1.0)
                            .min_w(0.0)
                            .gap(2.0)
                            .child(label_with_warning(k, "Display driver needed", k.c.warning.fg))
                            .child(
                                text("Can't add a display yet")
                                    .key("driver-title")
                                    .font(TextStyle { size: 22.0, line_height: 28.0, ..k.ty.ui_medium })
                                    .color(k.c.text_base)
                                    .wrap(),
                            ),
                    ),
            )
            .child(row().key("driver-actions").w_full().justify_end().child(button)),
    )
}

fn label_with_warning(k: &Kit, message: &str, color: rune::Color) -> El {
    row()
        .gap(6.0)
        .center_y()
        .child(icon(&glyphs::WARNING, 14.0).color(color).a11y_hidden())
        .child(text(message.to_owned()).font(k.ty.text_xsmall_medium).color(color))
}

/// Home keeps a single line for the permission onboarding could not get: without it nothing
/// reaches the tablet, and the pane is one click away.
#[cfg(target_os = "macos")]
pub fn permissions_warning(s: &State, k: &Kit) -> Option<El> {
    let permissions = s.permissions.filter(|permissions| permissions.missing())?;
    let (missing, pane, verb) = match (permissions.screen_recording, permissions.accessibility) {
        (false, false) => ("Screen Recording and Accessibility", SCREEN_RECORDING, "are"),
        (false, true) => ("Screen Recording", SCREEN_RECORDING, "is"),
        (true, false) => ("Accessibility", ACCESSIBILITY, "is"),
        (true, true) => return None,
    };
    let detail = format!("{missing} {verb} off, so the tablet can't show this Mac.");
    let button = Button::new("Open Settings…")
        .variant(ButtonVariant::Neutral)
        .control_size(ControlSize::Regular)
        .on_press(move |_: &mut State| crate::state::open_privacy_pane(pane))
        .build(k)
        .key("permissions-open");
    Some(
        card(k)
            .key("permissions-card")
            .border(1.0, k.c.warning.border)
            .child(
                row()
                    .w_full()
                    .padding(14.0)
                    .gap(12.0)
                    .center_y()
                    .child(icon(&glyphs::WARNING, 16.0).color(k.c.warning.fg).a11y_hidden())
                    .child(
                        col()
                            .grow(1.0)
                            .min_w(0.0)
                            .gap(2.0)
                            .child(
                                text("Permissions needed")
                                    .key("permissions-label")
                                    .font(k.ty.body_medium)
                                    .color(k.c.text_base),
                            )
                            .child(
                                text(detail)
                                    .key("permissions-detail")
                                    .font(k.ty.small)
                                    .color(k.c.text_muted)
                                    .wrap()
                                    .w_full(),
                            ),
                    )
                    .child(button),
            ),
    )
}
