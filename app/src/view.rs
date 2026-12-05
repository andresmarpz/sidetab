//! The window: status, the USB tablet, display settings, permissions and the footer.

use rune::{ChromeInsets, Color, Cx, El, ScrollSpec, TextStyle, col, el, row, text};
use rune_kit::{Button, ButtonVariant, ControlSize, Kit, SegmentedControl, Switch};

use crate::settings::{BITRATES, FRAME_RATES, Prefer, QUALITY_LABELS};
use crate::state::{Client, EngineState, State, Tablet, Transport};

const TITLE: TextStyle = TextStyle::new(17.0, 600.0);
const SUBTITLE: TextStyle = TextStyle::new(12.5, 400.0);
const METRIC: TextStyle = TextStyle::new(14.0, 600.0);
const CAPTION: TextStyle = TextStyle::new(11.0, 500.0);

const SCREEN_RECORDING: &str = "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture";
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
    k.metrics.segmented = Some(rune_kit::SegmentedMetrics { padding_x: 8.0, ..rune_kit::SegmentedMetrics::kit(&k) });
    let hair = 1.0 / cx.env().scale;
    let mut content = col()
        .key("content")
        .w_full()
        .grow(1.0)
        .min_h(0.0)
        .scroll(ScrollSpec::default())
        .px(18.0)
        .pb(12.0)
        .gap(14.0)
        .child(status_card(s, &k, hair));
    if s.permissions.is_some_and(|permissions| permissions.missing()) {
        content = content.child(permissions_section(s, &k, hair));
    }
    content = content
        .child(tablet_section(s, &k, hair))
        .child(display_section(s, &k, hair))
        .child(footer(s, &k));
    col()
        .key("window")
        .w_full()
        .h_full()
        .fill(k.c.page)
        .child(header(&k, cx.chrome_insets()))
        .child(content)
}

fn header(k: &Kit, insets: ChromeInsets) -> El {
    row()
        .key("header")
        .h(40.0)
        .w_full()
        .pl(insets.leading.max(18.0))
        .pr(18.0)
        .center_y()
        .window_drag()
        .child(text("Sidetab").key("app-title").font(TITLE).color(k.c.text_base))
}

fn status_card(s: &State, k: &Kit, hair: f32) -> El {
    let (title, detail, tone) = status_copy(s);
    let mut status_text = col()
        .key("status-text")
        .grow(1.0)
        .min_w(0.0)
        .gap(2.0)
        .child(text(title).key("status-title").font(TITLE).color(k.c.text_base).truncate())
        .child(text(detail).key("status-detail").font(SUBTITLE).color(k.c.text_muted).wrap());
    if let Some(note) = s.client.as_ref().and_then(screen_note) {
        status_text = status_text.child(text(note).key("status-screen").font(CAPTION).color(k.c.text_faint).truncate());
    }
    let mut head = row()
        .key("status-head")
        .w_full()
        .gap(12.0)
        .items_start()
        .child(dot(k, tone))
        .child(status_text);
    if s.client.is_some() {
        head = head.child(
            Button::new("Disconnect")
                .control_size(ControlSize::Regular)
                .on_press(|s: &mut State| s.disconnect())
                .build(k),
        );
    }
    let mut card = card(k, hair, "status-card").child(head);
    if s.client.is_some() {
        card = card.child(stats_row(s, k));
    }
    card
}

fn stats_row(s: &State, k: &Kit) -> El {
    let stats = s.stats;
    let value = |f: fn(&crate::state::Stats) -> f32, unit: &str| match stats {
        Some(stats) => format!("{:.1} {unit}", f(&stats)),
        None => "—".to_owned(),
    };
    row()
        .key("stats")
        .w_full()
        .gap(8.0)
        .child(metric(k, "stats-fps", "Frame rate", &value(|s| s.fps, "fps")))
        .child(metric(k, "stats-mbps", "Bandwidth", &value(|s| s.mbps, "Mbps")))
        .child(metric(k, "stats-rtt", "Latency", &value(|s| s.rtt_ms, "ms")))
}

fn metric(k: &Kit, key: &str, label: &str, value: &str) -> El {
    col()
        .key(key)
        .grow(1.0)
        .min_w(0.0)
        .gap(1.0)
        .pt(7.0)
        .px(10.0)
        .pb(6.0)
        .radius(k.radius.md)
        .fill(k.c.layer_02)
        .child(text(value).key("value").font(METRIC).color(k.c.text_base).truncate())
        .child(text(label).key("label").font(CAPTION).color(k.c.text_faint).truncate())
}

fn tablet_section(s: &State, k: &Kit, hair: f32) -> El {
    let (title, detail, tone) = tablet_copy(s);
    let head = row()
        .key("tablet-head")
        .w_full()
        .gap(12.0)
        .items_start()
        .child(dot(k, tone))
        .child(
            col()
                .key("tablet-text")
                .grow(1.0)
                .min_w(0.0)
                .gap(2.0)
                .child(text(title).key("tablet-title").font(k.ty.ui_medium).color(k.c.text_base).truncate())
                .child(text(detail).key("tablet-detail").font(SUBTITLE).color(k.c.text_muted).truncate()),
        );
    let mut body = card(k, hair, "tablet-card").child(head);
    if let Tablet::Found { installed, .. } = &s.tablet {
        let mut actions = row().key("tablet-actions").w_full().gap(8.0).justify_end();
        if s.apk.is_some() {
            let label = if *installed { "Update tablet app" } else { "Install tablet app" };
            actions = actions.child(
                Button::new(label)
                    .control_size(ControlSize::Regular)
                    .on_press(|s: &mut State| s.install_tablet_app())
                    .build(k),
            );
        }
        actions = actions.child(
            Button::new("Open on tablet")
                .variant(ButtonVariant::Neutral)
                .control_size(ControlSize::Regular)
                .on_press(|s: &mut State| s.open_on_tablet())
                .build(k),
        );
        body = body.child(actions);
    }
    section(k, "tablet", "Tablet over USB", body)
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
        .fit()
        .on_pick(|s: &mut State, index, _| s.set_position(index))
        .build(k);
    let priority = SegmentedControl::new(&["Sharpness", "Smoothness"], Some(settings.prefer_index()))
        .label("Priority")
        .fit()
        .on_pick(|s: &mut State, index, _| s.set_prefer(index))
        .build(k);
    let priority_caption = match settings.prefer {
        Prefer::Sharpness => "Native resolution first",
        Prefer::Smoothness => "Frame rate first",
    };
    let frame_rates: Vec<String> = FRAME_RATES.iter().map(|fps| format!("{fps} fps")).collect();
    let frame_rate = SegmentedControl::new(&frame_rates, Some(settings.fps_index()))
        .label("Frame rate")
        .fit()
        .on_pick(|s: &mut State, index, _| s.set_fps(index))
        .build(k);
    let quality = SegmentedControl::new(&QUALITY_LABELS, Some(settings.bitrate_index()))
        .label("Quality")
        .fit()
        .on_pick(|s: &mut State, index, _| s.set_bitrate(index))
        .build(k);
    let quality_caption = format!("{} Mbps", BITRATES[settings.bitrate_index()]);
    let idle = Switch::new(settings.idle_refresh)
        .label("Crisp text when idle")
        .hide_label()
        .on_toggle(|s: &mut State| s.toggle_idle_refresh())
        .build(k);
    let body = card(k, hair, "display-card")
        .child(stacked_row(k, "size-row", "Size", None, size))
        .child(separator(k, hair, "sep-position"))
        .child(inline_row(k, "position-row", "Position", None, position))
        .child(separator(k, hair, "sep-priority"))
        .child(stacked_row(k, "priority-row", "Priority", Some(priority_caption), priority))
        .child(separator(k, hair, "sep-fps"))
        .child(inline_row(k, "fps-row", "Frame rate", None, frame_rate))
        .child(separator(k, hair, "sep-quality"))
        .child(inline_row(k, "quality-row", "Quality", Some(&quality_caption), quality))
        .child(separator(k, hair, "sep-idle"))
        .child(toggle_row(
            k,
            "idle-row",
            "Crisp text when idle",
            "Re-sends a high-quality frame when the screen stops changing.",
            idle,
        ));
    section(k, "display", "Display", body)
}

fn permissions_section(s: &State, k: &Kit, hair: f32) -> El {
    let permissions = s.permissions.unwrap_or_default();
    let mut body = card(k, hair, "permissions-card");
    let mut first = true;
    if !permissions.screen_recording {
        body = body.child(permission_row(
            k,
            "permission-screen-recording",
            "Screen Recording",
            "Lets Sidetab capture this Mac's display.",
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
            "Lets touches on the tablet move the pointer.",
            ACCESSIBILITY,
        ));
    }
    section(k, "permissions", "Permissions", body)
}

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
                .child(text(label).key("label").font(k.ty.ui_medium).color(k.c.text_base).truncate())
                .child(text(detail).key("detail").font(SUBTITLE).color(k.c.text_muted).wrap()),
        )
        .child(
            Button::new("Open Settings…")
                .control_size(ControlSize::Regular)
                .on_press(move |_: &mut State| crate::state::open_privacy_pane(pane))
                .build(k),
        )
}

fn footer(s: &State, k: &Kit) -> El {
    let mut footer = col()
        .key("footer")
        .w_full()
        .gap(6.0)
        .px(2.0)
        .child(
            text("On Wi-Fi, open Sidetab on the tablet: it finds this Mac automatically.")
                .key("wifi-hint")
                .font(CAPTION)
                .color(k.c.text_faint)
                .wrap(),
        );
    if let Some(error) = &s.last_error {
        footer = footer.child(text(error).key("last-error").font(CAPTION).color(k.c.danger.fg).wrap());
    }
    footer
}

fn status_copy(s: &State) -> (String, String, Tone) {
    if let EngineState::Failed(reason) = &s.engine {
        return (reason_title(reason).to_owned(), reason.clone(), Tone::Bad);
    }
    if s.engine == EngineState::Missing {
        return ("Engine not found".into(), "Run scripts/build-mac.sh, then reopen Sidetab.".into(), Tone::Warn);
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
            "Plug in over USB, or open Sidetab on the tablet.".into(),
            Tone::Wait,
        ),
    }
}

/// "TCL TAB A1 Plus · 2400 × 1600 @ 60", without the parts the engine did not report.
fn stream_detail(client: &Client) -> String {
    let mut detail = client.device.clone();
    if client.stream_width_px > 0 && client.stream_height_px > 0 {
        detail.push_str(&format!(" · {} × {}", client.stream_width_px, client.stream_height_px));
        if client.fps > 0 {
            detail.push_str(&format!(" @ {}", client.fps));
        }
    }
    detail
}

fn screen_note(client: &Client) -> Option<String> {
    let scaled = (client.stream_width_px, client.stream_height_px) != (client.width_px, client.height_px);
    (scaled && client.width_px > 0 && client.height_px > 0)
        .then(|| format!("(screen {} × {})", client.width_px, client.height_px))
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

fn tablet_copy(s: &State) -> (String, String, Tone) {
    match &s.tablet {
        Tablet::Unknown => ("Looking for a tablet…".into(), "Checking adb.".into(), Tone::Wait),
        Tablet::NoDevice => (
            "No tablet plugged in".into(),
            "Connect the tablet with a USB cable.".into(),
            Tone::Wait,
        ),
        Tablet::NoAdb => (
            "adb not found".into(),
            "Install the Android platform tools, or set ADB.".into(),
            Tone::Warn,
        ),
        Tablet::Unauthorized => (
            "USB debugging not authorized".into(),
            "Accept the prompt on the tablet.".into(),
            Tone::Warn,
        ),
        Tablet::Offline => ("Tablet offline".into(), "Unplug the cable and plug it back in.".into(), Tone::Warn),
        Tablet::Found { model, installed } => (
            format!("Tablet found: {model}"),
            match (*installed, s.apk.is_some()) {
                (true, _) => "The tablet app is installed.".into(),
                (false, true) => "The tablet app is not installed yet.".into(),
                (false, false) => "No tablet app bundled: run scripts/build-android.sh.".into(),
            },
            Tone::Ok,
        ),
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
        .gap(10.0)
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

fn separator(k: &Kit, hair: f32, key: &str) -> El {
    el().key(key).w_full().h(hair).fill(k.c.border_muted).a11y_hidden()
}

fn stacked_row(k: &Kit, key: &str, label: &str, caption: Option<&str>, control: El) -> El {
    let mut text_column = col()
        .key("text")
        .gap(1.0)
        .child(text(label).key("label").font(k.ty.ui_medium).color(k.c.text_base));
    if let Some(caption) = caption {
        text_column = text_column.child(text(caption).key("caption").font(SUBTITLE).color(k.c.text_muted).wrap());
    }
    col().key(key).w_full().gap(8.0).child(text_column).child(control)
}

fn inline_row(k: &Kit, key: &str, label: &str, caption: Option<&str>, control: El) -> El {
    let mut text_column = col()
        .key("text")
        .grow(1.0)
        .min_w(0.0)
        .gap(1.0)
        .child(text(label).key("label").font(k.ty.ui_medium).color(k.c.text_base).truncate());
    if let Some(caption) = caption {
        text_column = text_column.child(text(caption).key("caption").font(SUBTITLE).color(k.c.text_muted).truncate());
    }
    row().key(key).w_full().gap(12.0).center_y().child(text_column).child(control)
}

fn toggle_row(k: &Kit, key: &str, label: &str, caption: &str, control: El) -> El {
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
                .gap(1.0)
                .child(text(label).key("label").font(k.ty.ui_medium).color(k.c.text_base))
                .child(text(caption).key("caption").font(SUBTITLE).color(k.c.text_muted).wrap()),
        )
        .child(control)
}
