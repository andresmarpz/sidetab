//! The window: one centred column of status, display settings, advanced options and permissions.

use rune::{ChromeInsets, Color, Cx, El, ScrollSpec, TextStyle, col, el, row, text};
use rune_kit::{
    Button, ButtonVariant, Collapsible, ControlSize, Kit, SegmentedControl, SegmentedMetrics, Switch, TextInput,
};

use crate::settings::{BITRATES, FRAME_RATES, Prefer, QUALITY_LABELS};
use crate::state::{
    Client, EngineState, PairedTablet, PairKind, PairQrState, PairRequest, Presence, State, Tablet,
    Transport,
};

/// The content column stops here, so a wide window keeps one readable measure.
const COLUMN: f32 = 480.0;
const MARGIN: f32 = 20.0;
/// The titlebar band the traffic lights sit in; the window draws it itself.
pub const HEADER: f32 = 38.0;

const TITLE: TextStyle = TextStyle::new(17.0, 600.0);
const SUBTITLE: TextStyle = TextStyle::new(12.0, 400.0);
const CAPTION: TextStyle = TextStyle::new(11.0, 500.0);
const WINDOW_TITLE: TextStyle = TextStyle::new(13.0, 600.0);
/// The pairing code: large tabular digits, so both screens read the same shape.
const CODE: TextStyle = TextStyle::new(30.0, 600.0).features("'tnum' 1").tracking(2.5);

/// The signed Virtual Display Driver release page, when the engine sends no URL of its own.
const DRIVER_URL: &str = "https://github.com/VirtualDrivers/Virtual-Display-Driver/releases";

#[cfg(target_os = "macos")]
const SCREEN_RECORDING: &str = "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture";
#[cfg(target_os = "macos")]
const ACCESSIBILITY: &str = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility";

#[derive(Clone, Copy, PartialEq, Eq)]
enum Tone {
    Ok,
    Wait,
    Warn,
    Bad,
}

pub fn view(s: &State, cx: &mut Cx<State>) -> El {
    // Sidetab ships dark; there is no appearance setting yet.
    let mut k = Kit::neutral(true);
    k.metrics.segmented = Some(SegmentedMetrics { padding_x: 5.0, ..SegmentedMetrics::kit(&k) });
    // Segment labels read at 12 so the four Size choices stay whole in the narrowest window.
    let mut segments = k.clone();
    segments.ty.ui = TextStyle { line_height: 16.0, ..TextStyle::new(12.0, 400.0) };
    let hair = 1.0 / cx.env().scale;

    let mut content = col().key("content").w_full().max_w(COLUMN).gap(16.0);
    if let Some(request) = &s.pair_request {
        content = content.child(pairing_card(request, &k, hair));
    }
    content = content.child(status_card(s, &k, hair));
    #[cfg(target_os = "macos")]
    if s.permissions.is_some_and(|permissions| permissions.missing()) {
        content = content.child(permissions_section(s, &k, hair));
    }
    content = content.child(display_section(s, &segments, hair));
    if !matches!(s.pair_qr, PairQrState::Idle) {
        content = content.child(pair_qr_card(s, &k, hair));
    }
    content = content.child(tablets_section(s, &k, hair)).child(advanced_section(s, &segments, hair));
    if let Some(error) = &s.last_error {
        content = content.child(text(error).key("last-error").font(CAPTION).color(k.c.danger.fg).wrap().px(2.0));
    }

    col()
        .key("window")
        .w_full()
        .h_full()
        .fill(k.c.page)
        .child(header(&k, cx.chrome_insets()))
        .child(
            row()
                .key("viewport")
                .w_full()
                .grow(1.0)
                .min_h(0.0)
                .scroll(ScrollSpec::default())
                .items_start()
                .justify_center()
                .px(MARGIN)
                .pt(6.0)
                .pb(MARGIN)
                .child(content),
        )
}

fn header(k: &Kit, insets: ChromeInsets) -> El {
    // Centred like a native title, so it never runs under the traffic lights at any width.
    row()
        .key("header")
        .h(insets.height.max(HEADER))
        .w_full()
        .pl(insets.leading)
        .pr(insets.trailing)
        .center_y()
        .justify_center()
        .window_drag()
        .child(text("Sidetab").key("app-title").font(WINDOW_TITLE).color(k.c.text_muted))
}

/// The one thing that needs an answer: the tablet's code, or one click for a USB tablet.
fn pairing_card(request: &PairRequest, k: &Kit, hair: f32) -> El {
    let usb = request.kind == PairKind::Usb;
    let detail = match (&request.adb_model, usb) {
        (Some(model), true) => format!("Connected over USB · {model}"),
        (None, true) => "Connected over USB. No tablet is attached through adb — only pair if you just plugged one in."
            .to_owned(),
        _ => "Make sure the tablet shows the same code.".to_owned(),
    };
    let mut card = card(k, hair, "pairing-card")
        .gap(10.0)
        .border(1.0, k.c.border_base)
        .child(
            col()
                .key("pairing-text")
                .w_full()
                .gap(3.0)
                .child(
                    text(format!("Pair with {}?", request.name))
                        .key("pairing-title")
                        .font(TITLE)
                        .color(k.c.text_base)
                        .wrap(),
                )
                .child(text(detail).key("pairing-detail").font(SUBTITLE).color(k.c.text_muted).wrap()),
        );
    if !usb {
        card = card.child(text(&request.code).key("pairing-code").font(CODE).color(k.c.text_base));
    }
    card.child(
        row()
            .key("pairing-actions")
            .w_full()
            .gap(8.0)
            .justify_end()
            .child(
                Button::new(if usb { "Not now" } else { "Don't pair" })
                    .variant(ButtonVariant::Neutral)
                    .control_size(ControlSize::Small)
                    .on_press(|s: &mut State| s.answer_pair(false))
                    .build(k),
            )
            .child(
                Button::new("Pair")
                    .variant(ButtonVariant::Submit)
                    .control_size(ControlSize::Small)
                    .on_press(|s: &mut State| s.answer_pair(true))
                    .build(k),
            ),
    )
}

/// The QR sheet: a code to scan, its countdown, and how to close or replace it.
fn pair_qr_card(s: &State, k: &Kit, hair: f32) -> El {
    let mut card = card(k, hair, "pair-qr-card")
        .gap(10.0)
        .border(1.0, k.c.border_base)
        .child(
            col()
                .key("pair-qr-text")
                .w_full()
                .gap(3.0)
                .child(text("Pair with QR code").key("pair-qr-title").font(TITLE).color(k.c.text_base))
                .child(
                    text("Open Sidetab on the tablet, tap Scan QR code and point it at this code.")
                        .key("pair-qr-detail")
                        .font(SUBTITLE)
                        .color(k.c.text_muted)
                        .wrap(),
                ),
        );
    let mut expired = false;
    match &s.pair_qr {
        PairQrState::Ready(qr) => {
            card = card.child(
                row()
                    .key("pair-qr-image")
                    .w_full()
                    .justify_center()
                    .child(crate::qr::qr_code(&qr.image, 200.0)),
            );
            let secs = s.pair_qr_remaining_secs().unwrap_or(0);
            card = card.child(
                text(format!("Expires in {secs}s")).key("pair-qr-countdown").font(SUBTITLE).color(k.c.text_muted),
            );
        }
        PairQrState::Expired { .. } => {
            expired = true;
            card = card.child(
                text("This code expired.").key("pair-qr-status").font(SUBTITLE).color(k.c.text_base).wrap(),
            );
        }
        PairQrState::Error(message) => {
            card = card
                .child(text(message).key("pair-qr-status").font(SUBTITLE).color(k.c.danger.fg).wrap());
        }
        PairQrState::Loading | PairQrState::Idle => {}
    }
    let action = if expired {
        Button::new("New code").control_size(ControlSize::Small).on_press(|s: &mut State| s.request_pair_qr())
    } else {
        Button::new("Close")
            .variant(ButtonVariant::Neutral)
            .control_size(ControlSize::Small)
            .on_press(|s: &mut State| s.close_pair_qr())
    };
    card.child(row().key("pair-qr-actions").w_full().justify_end().child(action.build(k)))
}

fn status_card(s: &State, k: &Kit, hair: f32) -> El {
    let (title, detail, tone) = status_copy(s);
    let mut title_row = row()
        .key("status-title-row")
        .w_full()
        .gap(10.0)
        .items_center()
        .child(text(title).key("status-title").font(TITLE).color(k.c.text_base).wrap().grow(1.0).min_w(0.0));
    if s.client.is_some() {
        title_row = title_row.child(
            Button::new("Disconnect")
                .variant(ButtonVariant::Neutral)
                .control_size(ControlSize::Small)
                .on_press(|s: &mut State| s.disconnect())
                .build(k),
        );
    } else if tablet_attached(s) {
        title_row = title_row.child(
            Button::new("Open on tablet")
                .variant(ButtonVariant::Ghost)
                .control_size(ControlSize::Small)
                .on_press(|s: &mut State| s.open_on_tablet())
                .build(k),
        );
    }
    let mut body = col()
        .key("status-text")
        .grow(1.0)
        .min_w(0.0)
        .gap(2.0)
        .child(title_row)
        .child(text(detail).key("status-detail").font(SUBTITLE).color(k.c.text_muted).wrap());
    if let Some(client) = &s.client {
        body = body.child(
            text(stats_line(s, client))
                .key("status-stats")
                .font(SUBTITLE)
                .color(k.c.text_faint)
                .wrap(),
        );
    }
    let head = row()
        .key("status-head")
        .w_full()
        .gap(11.0)
        .items_start()
        .child(dot(k, tone))
        .child(body);
    let mut card = card(k, hair, "status-card").child(head);
    if let Some(notice) = notice(s, k) {
        card = card.child(separator(k, hair, "sep-notice")).child(notice);
    }
    card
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

fn notice(s: &State, k: &Kit) -> Option<El> {
    if let EngineState::Failed(reason) = &s.engine {
        return Some(notice_row(k, Tone::Bad, reason, None));
    }
    if s.no_engine_response {
        return Some(notice_row(k, Tone::Warn, "No response from the engine — it may be restarting.", None));
    }
    if let Some(driver) = &s.driver
        && !driver.installed
    {
        let url = driver.url.clone().unwrap_or_else(|| DRIVER_URL.to_owned());
        return Some(
            notice_row(
                k,
                Tone::Warn,
                "Install the display driver — Windows needs it to add a screen.",
                Some(
                    Button::new("Get driver")
                        .control_size(ControlSize::Small)
                        .on_press(move |_: &mut State| crate::state::open_url(&url))
                        .build(k),
                ),
            )
            .key("driver-notice"),
        );
    }
    if let Some((message, _)) = &s.pair_note {
        return Some(notice_row(k, Tone::Ok, message, None));
    }
    let tablet_notice = match &s.tablet {
        Tablet::Unauthorized => Some(notice_row(
            k,
            Tone::Warn,
            "USB debugging not authorized — accept the prompt on the tablet.",
            None,
        )),
        Tablet::Offline => Some(notice_row(
            k,
            Tone::Warn,
            "Tablet offline — unplug the cable and plug it back in.",
            None,
        )),
        Tablet::NoAdb => Some(notice_row(
            k,
            Tone::Warn,
            "adb not found — install the Android platform tools, or set ADB.",
            None,
        )),
        Tablet::Found { installing: true, .. } => {
            Some(notice_row(k, Tone::Wait, "Installing the tablet app…", None))
        }
        Tablet::Found { installed: false, .. } if s.apk.is_some() => Some(notice_row(
            k,
            Tone::Warn,
            "Tablet app not installed.",
            Some(
                Button::new("Install")
                    .control_size(ControlSize::Small)
                    .on_press(|s: &mut State| s.install_tablet_app())
                    .build(k),
            ),
        )),
        Tablet::Found { installed: false, .. } => Some(notice_row(
            k,
            Tone::Warn,
            "No tablet app bundled — build it with scripts/build-android.sh.",
            None,
        )),
        _ => None,
    };
    tablet_notice.or_else(|| s.usb_notice.as_deref().map(|message| notice_row(k, Tone::Warn, message, None)))
}

fn notice_row(k: &Kit, tone: Tone, message: &str, action: Option<El>) -> El {
    let mut body = col()
        .key("notice")
        .w_full()
        .gap(8.0)
        .child(
            row()
                .key("notice-text")
                .w_full()
                .gap(9.0)
                .items_start()
                .child(dot(k, tone))
                .child(text(message).key("message").font(k.ty.ui).color(k.c.text_base).wrap().grow(1.0).min_w(0.0)),
        );
    if let Some(action) = action {
        body = body.child(row().key("notice-actions").w_full().justify_end().child(action));
    }
    body
}

fn tablet_attached(s: &State) -> bool {
    matches!(s.tablet, Tablet::Found { installed: true, installing: false, .. })
        && !matches!(s.engine, EngineState::Failed(_) | EngineState::Missing)
}

fn display_section(s: &State, k: &Kit, hair: f32) -> El {
    let settings = &s.settings;
    let size = SegmentedControl::new(&["More space", "Balanced", "Larger text", "Largest"], Some(settings.scale_index()))
        .label("Size")
        .width(None)
        .on_pick(|s: &mut State, index, _| s.set_scale(index))
        .build(k);
    let position = SegmentedControl::new(&["Remember", "Left", "Right"], Some(settings.position_index()))
        .label("Position")
        .width(None)
        .on_pick(|s: &mut State, index, _| s.set_position(index))
        .build(k);
    let mut size_row = col().key("size-row").w_full().gap(8.0).child(setting_label(k, "Size", None)).child(size);
    if let Some(caption) = display_caption(s) {
        size_row = size_row.child(
            text(caption).key("looks-like").font(SUBTITLE).color(k.c.text_muted).mt(-2.0).wrap(),
        );
    }
    let body = card(k, hair, "display-card")
        .gap(18.0)
        .child(size_row)
        .child(setting_row(k, "position-row", "Position", None).child(position));
    section(k, "display", "Display", body)
}

/// What the tablet shows at the chosen scale: its screen size divided by the scale.
fn display_caption(s: &State) -> Option<String> {
    let client = s.client.as_ref()?;
    if client.width_px == 0 || client.height_px == 0 {
        return None;
    }
    let width = (client.width_px as f32 / s.settings.scale).round() as u32;
    let height = (client.height_px as f32 / s.settings.scale).round() as u32;
    Some(format!("Looks like {width} × {height}"))
}

/// The computer's own name and the tablets allowed to stream to it.
fn tablets_section(s: &State, k: &Kit, hair: f32) -> El {
    let mut body = card(k, hair, "tablets-card").gap(10.0).child(computer_row(s, k));
    body = body.child(separator(k, hair, "sep-tablets"));
    if s.tablets.is_empty() {
        body = body.child(
            col()
                .key("tablets-empty")
                .w_full()
                .gap(2.0)
                .child(text("No tablets paired yet.").key("label").font(k.ty.ui).color(k.c.text_base))
                .child(
                    text("Pair from the tablet, or plug it in over USB.")
                        .key("detail")
                        .font(SUBTITLE)
                        .color(k.c.text_muted)
                        .wrap(),
                ),
        );
    } else {
        for (index, tablet) in s.tablets.iter().enumerate() {
            if index > 0 {
                body = body.child(separator(k, hair, "sep-tablet"));
            }
            body = body.child(tablet_row(s, tablet, k));
        }
    }
    body = body.child(
        row().key("pair-qr-row").w_full().justify_end().child(
            Button::new("Pair with QR code")
                .variant(ButtonVariant::Neutral)
                .control_size(ControlSize::Small)
                .on_press(|s: &mut State| s.request_pair_qr())
                .build(k)
                .key("pair-qr-button"),
        ),
    );
    section(k, "tablets", "Tablets", body)
}

fn computer_row(s: &State, k: &Kit) -> El {
    if s.renaming {
        let field = TextInput::new(&s.rename_edit)
            .label("Computer name")
            .width(None)
            .on_edit(|s: &mut State| &mut s.rename_edit)
            .on_submit(|s: &mut State, _| s.commit_rename())
            .build(k);
        return col()
            .key("computer-rename")
            .w_full()
            .gap(6.0)
            .child(
                text("Computer name")
                    .key("label")
                    .font(CAPTION)
                    .color(k.c.text_muted)
                    .px(2.0),
            )
            .child(field)
            .child(
                row()
                    .key("rename-actions")
                    .w_full()
                    .gap(8.0)
                    .justify_end()
                    .child(
                        Button::new("Cancel")
                            .variant(ButtonVariant::GhostMuted)
                            .control_size(ControlSize::Small)
                            .on_press(|s: &mut State| s.cancel_rename())
                            .build(k),
                    )
                    .child(
                        Button::new("Save")
                            .variant(ButtonVariant::Submit)
                            .control_size(ControlSize::Small)
                            .on_press(|s: &mut State| s.commit_rename())
                            .build(k),
                    ),
            );
    }
    row()
        .key("computer-row")
        .w_full()
        .gap(12.0)
        .center_y()
        .child(
            col()
                .key("computer-text")
                .grow(1.0)
                .min_w(0.0)
                .gap(2.0)
                .child(
                    text(crate::paths::THIS_OS.computer_label())
                        .key("label")
                        .font(CAPTION)
                        .color(k.c.text_muted),
                )
                .child(text(s.computer_name()).key("value").font(k.ty.ui_medium).color(k.c.text_base).wrap()),
        )
        .child(
            Button::new("Rename")
                .variant(ButtonVariant::GhostMuted)
                .control_size(ControlSize::Small)
                .on_press(|s: &mut State| s.begin_rename())
                .build(k),
        )
}

fn tablet_row(s: &State, tablet: &PairedTablet, k: &Kit) -> El {
    if s.confirm_forget.as_deref() == Some(tablet.id.as_str()) {
        let id = tablet.id.clone();
        return col()
            .key("forget-confirm")
            .w_full()
            .gap(8.0)
            .child(
                text(format!("Forget {}? The tablet will need to pair again.", tablet.name))
                    .key("question")
                    .font(SUBTITLE)
                    .color(k.c.text_base)
                    .wrap(),
            )
            .child(
                row()
                    .key("forget-actions")
                    .w_full()
                    .gap(8.0)
                    .justify_end()
                    .child(
                        Button::new("Cancel")
                            .variant(ButtonVariant::GhostMuted)
                            .control_size(ControlSize::Small)
                            .on_press(|s: &mut State| s.cancel_forget())
                            .build(k),
                    )
                    .child(
                        Button::new("Forget")
                            .variant(ButtonVariant::Danger)
                            .control_size(ControlSize::Small)
                            .on_press(move |s: &mut State| s.forget(&id))
                            .build(k),
                    ),
            );
    }
    let id = tablet.id.clone();
    let tone = match s.presence(&tablet.id) {
        Some(Presence::Active) => Tone::Ok,
        Some(Presence::Standby) | None => Tone::Wait,
    };
    row()
        .key(format!("tablet-{}", tablet.id))
        .w_full()
        .gap(11.0)
        .center_y()
        .child(dot_centered(k, tone))
        .child(
            col()
                .key("tablet-text")
                .grow(1.0)
                .min_w(0.0)
                .gap(2.0)
                .child(text(&tablet.name).key("name").font(k.ty.ui_medium).color(k.c.text_base).wrap())
                .child(
                    text(s.tablet_status(tablet))
                        .key("status")
                        .font(SUBTITLE)
                        .color(k.c.text_muted)
                        .wrap(),
                ),
        )
        .child(
            Button::new("Forget")
                .variant(ButtonVariant::GhostMuted)
                .control_size(ControlSize::Small)
                .on_press(move |s: &mut State| s.ask_to_forget(&id))
                .build(k),
        )
}

fn advanced_section(s: &State, k: &Kit, hair: f32) -> El {
    let settings = &s.settings;
    let priority = SegmentedControl::new(&["Sharpness", "Smoothness"], Some(settings.prefer_index()))
        .label("Priority")
        .width(None)
        .on_pick(|s: &mut State, index, _| s.set_prefer(index))
        .build(k);
    let priority_caption = match settings.prefer {
        Prefer::Sharpness => "Native resolution first",
        Prefer::Smoothness => "Frame rate first",
    };
    let frame_rates: Vec<String> = FRAME_RATES.iter().map(|fps| format!("{fps} fps")).collect();
    let frame_rate = SegmentedControl::new(&frame_rates, Some(settings.fps_index()))
        .label("Frame rate")
        .width(None)
        .on_pick(|s: &mut State, index, _| s.set_fps(index))
        .build(k);
    let quality = SegmentedControl::new(&QUALITY_LABELS, Some(settings.bitrate_index()))
        .label("Quality")
        .width(None)
        .on_pick(|s: &mut State, index, _| s.set_bitrate(index))
        .build(k);
    let quality_caption = format!("{} Mbps", BITRATES[settings.bitrate_index()]);
    let idle = Switch::new(settings.idle_refresh)
        .label("Exact pixels when still")
        .hide_label()
        .on_toggle(|s: &mut State| s.toggle_idle_refresh())
        .build(k);

    let body = col()
        .key("advanced-body")
        .w_full()
        .gap(18.0)
        .pt(12.0)
        .pb(12.0)
        .child(setting_row(k, "priority-row", "Priority", Some(priority_caption)).child(priority))
        .child(setting_row(k, "fps-row", "Frame rate", None).child(frame_rate))
        .child(setting_row(k, "quality-row", "Quality", Some(&quality_caption)).child(quality))
        .child(
            row()
                .key("idle-row")
                .w_full()
                .gap(12.0)
                .center_y()
                .child(
                    setting_label(
                        k,
                        "Exact pixels when still",
                        Some("Once the screen stops changing, the tablet shows the computer's exact pixels."),
                    )
                    .grow(1.0)
                    .min_w(0.0),
                )
                .child(idle),
        );

    let label_font = k.ty.ui_medium;
    let disclosure = Collapsible::new("Advanced", settings.advanced)
        .title_with(move |_, ink| text("Advanced").key("title").font(label_font).color(ink))
        .arrow_always()
        .arrow_end()
        .on_toggle(|s: &mut State| s.toggle_advanced())
        .child(body)
        .build(k);
    card(k, hair, "advanced-card").px(12.0).py(2.0).child(disclosure)
}

#[cfg(target_os = "macos")]
fn permissions_section(s: &State, k: &Kit, hair: f32) -> El {
    let permissions = s.permissions.unwrap_or_default();
    let mut body = card(k, hair, "permissions-card");
    let mut first = true;
    if !permissions.screen_recording {
        body = body.child(permission_row(
            k,
            "permission-screen-recording",
            "Screen Recording",
            "Capture this Mac's display.",
            SCREEN_RECORDING,
        ));
        first = false;
    }
    if !permissions.accessibility {
        if !first {
            body = body.child(separator(k, hair, "sep-permissions"));
        }
        body = body.child(permission_row(
            k,
            "permission-accessibility",
            "Accessibility",
            "Move the pointer from the tablet.",
            ACCESSIBILITY,
        ));
    }
    section(k, "permissions", "Permissions", body)
}

#[cfg(target_os = "macos")]
fn permission_row(k: &Kit, key: &str, label: &str, detail: &str, pane: &'static str) -> El {
    row()
        .key(key)
        .w_full()
        .gap(12.0)
        .center_y()
        .child(
            col()
                .key("text")
                .grow(1.0)
                .min_w(0.0)
                .gap(2.0)
                .child(text(label).key("label").font(k.ty.ui_medium).color(k.c.text_base).wrap())
                .child(text(detail).key("detail").font(SUBTITLE).color(k.c.text_muted).wrap()),
        )
        .child(
            Button::new("Open Settings…")
                .control_size(ControlSize::Small)
                .on_press(move |_: &mut State| crate::state::open_privacy_pane(pane))
                .build(k),
        )
}

fn status_copy(s: &State) -> (String, String, Tone) {
    if let EngineState::Cooling { retry_in, reason } = &s.engine {
        let detail = reason.clone().unwrap_or_else(|| "It exits right after it starts.".into());
        return (format!("Engine keeps stopping — retrying in {retry_in}s"), detail, Tone::Warn);
    }
    if let EngineState::Failed(reason) = &s.engine {
        return (reason_title(reason).to_owned(), "Reopen Sidetab to try again.".into(), Tone::Bad);
    }
    if s.engine == EngineState::Missing {
        let detail = if cfg!(target_os = "windows") {
            "Reinstall Sidetab."
        } else {
            "Run scripts/build-mac.sh, then reopen Sidetab."
        };
        return ("Engine not found".into(), detail.into(), Tone::Warn);
    }
    match (&s.client, &s.engine) {
        (Some(client), _) => {
            let transport = match client.transport {
                Transport::Usb => "USB",
                Transport::Wifi => "Wi-Fi",
            };
            (format!("Connected over {transport}"), stream_detail(client), Tone::Ok)
        }
        (None, EngineState::Starting) => ("Starting engine…".into(), "Sidetab is setting up.".into(), Tone::Wait),
        _ => (
            "Waiting for tablet".into(),
            "Plug in the tablet, or open Sidetab on it over Wi-Fi.".into(),
            Tone::Wait,
        ),
    }
}

/// "TCL TAB A1 Plus · 2400 × 1600 · 60 Hz", without the parts the engine did not report.
fn stream_detail(client: &Client) -> String {
    let mut detail = device_name(&client.device);
    if client.stream_width_px > 0 && client.stream_height_px > 0 {
        detail.push_str(&format!(" · {} × {}", client.stream_width_px, client.stream_height_px));
        if client.fps > 0 {
            detail.push_str(&format!(" · {} Hz", client.fps));
        }
    }
    detail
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

fn tone_color(k: &Kit, tone: Tone) -> Color {
    match tone {
        Tone::Ok => k.c.success.fg,
        Tone::Wait => k.c.text_faint,
        Tone::Warn => k.c.warning.fg,
        Tone::Bad => k.c.danger.fg,
    }
}

fn card(k: &Kit, hair: f32, key: &str) -> El {
    col()
        .key(key)
        .w_full()
        .padding(12.0)
        .gap(12.0)
        .radius(k.radius.lg)
        .fill(k.c.layer_01)
        .border(hair, k.c.border_muted)
}

fn section(k: &Kit, key: &str, title: &str, body: El) -> El {
    col()
        .key(format!("{key}-section"))
        .w_full()
        .gap(6.0)
        .child(text(title).key("header").font(k.ty.small_medium).color(k.c.text_muted).px(2.0).a11y_hidden())
        .child(body)
}

fn dot(k: &Kit, tone: Tone) -> El {
    el().key("dot").size(9.0, 9.0).mt(6.0).radius(4.5).fill(tone_color(k, tone)).a11y_hidden()
}

fn dot_centered(k: &Kit, tone: Tone) -> El {
    el().key("dot").size(9.0, 9.0).radius(4.5).fill(tone_color(k, tone)).a11y_hidden()
}

fn separator(k: &Kit, hair: f32, key: &str) -> El {
    el().key(key).w_full().h(hair).fill(k.c.border_muted).a11y_hidden()
}

/// A label line, an optional muted caption, and the control below at the card's full width.
fn setting_row(k: &Kit, key: &str, label: &str, caption: Option<&str>) -> El {
    col().key(key).w_full().gap(8.0).child(setting_label(k, label, caption))
}

fn setting_label(k: &Kit, label: &str, caption: Option<&str>) -> El {
    let mut column = col()
        .key("text")
        .gap(1.0)
        .child(text(label).key("label").font(k.ty.ui_medium).color(k.c.text_base).wrap());
    if let Some(caption) = caption {
        column = column.child(text(caption).key("caption").font(SUBTITLE).color(k.c.text_muted).wrap());
    }
    column
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::settings::Settings;
    use crate::state::{Display, Permissions, Stats};
    use rune::{App, AppSpec, Env, Runtime};

    fn client(width_px: u32, height_px: u32) -> Client {
        Client {
            id: Some("8a41d0".into()),
            device: "TCL TAB A1 Plus".into(),
            transport: Transport::Usb,
            width_px,
            height_px,
            stream_width_px: width_px,
            stream_height_px: height_px,
            fps: 60,
        }
    }

    fn paired(id: &str, name: &str, last_seen: Option<&str>) -> PairedTablet {
        PairedTablet { id: id.into(), name: name.into(), last_seen: last_seen.map(str::to_owned) }
    }

    fn connected(size: (f32, f32)) -> Runtime<State> {
        let spec = AppSpec::<State>::new(
            "Sidetab",
            size,
            || {
                let mut state = State::new();
                state.settings = Settings::default();
                state.engine = EngineState::Ready;
                state.client = Some(client(2400, 1600));
                state.display = Some(Display { width_pt: 1600.0, height_pt: 1067.0 });
                state.stats = Some(Stats { fps: 59.7, mbps: 11.2, rtt_ms: 3.8, skipped: 0 });
                state.permissions = Some(Permissions { screen_recording: true, accessibility: true });
                state.tablet = Tablet::Found { model: "TCL TAB A1 Plus".into(), installed: true, installing: false };
                state
            },
            crate::build_view,
        );
        let mut rt = App::new(spec).headless_runtime(size, Env::new(true, 1.0));
        rt.frame(0.0);
        rt
    }

    #[test]
    fn the_column_stays_centred_and_advanced_mounts_only_when_open() {
        for width in [380.0, 460.0, 1000.0] {
            let mut rt = connected((width, 700.0));
            let (column, _) = rt.find("content").expect("the content column");
            assert!((column - width / 2.0).abs() < 1.0, "column centred at {width}: {column}");
            let (card, _) = rt.find("display-card").expect("the Display card");
            assert!((card - width / 2.0).abs() < 1.0, "card centred at {width}: {card}");
            let (tablets, _) = rt.find("tablets-card").expect("the Tablets card");
            assert!((tablets - width / 2.0).abs() < 1.0, "tablets card centred at {width}: {tablets}");
            assert!(rt.find("advanced-body").is_none(), "collapsed by default");
            rt.update(|state, _| state.settings.advanced = true);
            rt.frame(0.0);
            assert!(rt.find("advanced-body").is_some(), "the remembered open state shows it");
        }
    }

    #[test]
    fn a_pairing_request_puts_its_card_above_the_status() {
        let mut rt = connected((460.0, 700.0));
        rt.update(|state, _| {
            state.pair_request = Some(PairRequest {
                id: "8a41d0".into(),
                name: "TCL TAB A1 Plus".into(),
                code: "042 917".into(),
                transport: Transport::Wifi,
                kind: PairKind::Code,
                adb_model: None,
                expires_at: std::time::Instant::now() + std::time::Duration::from_secs(50),
            });
        });
        rt.frame(0.0);
        let (_, card_y) = rt.find("pairing-card").expect("the pairing card");
        let (_, status_y) = rt.find("status-card").expect("the status card");
        assert!(card_y < status_y, "the question sits above the status: {card_y} < {status_y}");
        assert!(rt.find("pairing-code").is_some());
        assert!(rt.find("pairing-actions").is_some());

        rt.update(|state, _| state.answer_pair(false));
        rt.frame(0.0);
        assert!(rt.find("pairing-card").is_none(), "an answer closes it");
    }

    #[test]
    fn the_tablets_section_names_the_computer_and_each_paired_tablet() {
        let mut rt = connected((460.0, 700.0));
        rt.update(|state, _| {
            state.tablets = vec![
                paired("8a41d0", "TCL TAB A1 Plus", Some("2026-12-05T18:20:00Z")),
                paired("b7e210", "Pixel Tablet", Some("2026-11-28T09:12:00Z")),
            ];
            state.set_presence("8a41d0", Presence::Active);
        });
        rt.frame(0.0);
        assert!(rt.find("computer-row").is_some(), "the computer's name has a row");
        let (_, first) = rt.find("tablet-8a41d0").expect("the active tablet");
        let (_, second) = rt.find("tablet-b7e210").expect("the quiet tablet");
        assert!(first < second, "pairing order is the list order");

        rt.update(|state, _| {
            state.tablets.clear();
        });
        rt.frame(0.0);
        assert!(rt.find("tablets-empty").is_some(), "an empty list says so");
    }

    #[test]
    fn forgetting_a_tablet_asks_in_place_first() {
        let mut rt = connected((460.0, 700.0));
        rt.update(|state, _| {
            state.tablets = vec![paired("8a41d0", "TCL TAB A1 Plus", None)];
            state.ask_to_forget("8a41d0");
        });
        rt.frame(0.0);
        assert!(rt.find("forget-confirm").is_some());
        rt.update(|state, _| state.cancel_forget());
        rt.frame(0.0);
        assert!(rt.find("forget-confirm").is_none(), "Cancel restores the row");
        assert!(rt.find("tablet-8a41d0").is_some());
    }

    #[test]
    fn the_driver_notice_shows_only_while_the_driver_is_missing() {
        let mut rt = connected((460.0, 700.0));
        rt.update(|state, _| {
            state.driver = Some(crate::state::Driver { installed: false, url: Some("https://example.com".into()) });
        });
        rt.frame(0.0);
        assert!(rt.find("driver-notice").is_some(), "a missing driver has a row");
        rt.update(|state, _| state.driver = Some(crate::state::Driver { installed: true, url: None }));
        rt.frame(0.0);
        assert!(rt.find("driver-notice").is_none(), "an installed driver says nothing");
    }

    #[test]
    fn the_size_caption_divides_the_screen_by_the_scale() {
        let mut state = State::new();
        state.settings = Settings::default();
        assert_eq!(display_caption(&state), None, "no tablet, no caption");
        state.client = Some(client(2400, 1600));
        assert_eq!(display_caption(&state).as_deref(), Some("Looks like 1200 × 800"));
        state.settings.scale = 1.0;
        assert_eq!(display_caption(&state).as_deref(), Some("Looks like 2400 × 1600"));
        state.client = Some(client(0, 0));
        assert_eq!(display_caption(&state), None, "an unreported size says nothing");
    }
}

