//! The Display, Streaming, General and About sections.

use rune::{El, LoginItemStatus, col, row, text};
use rune_kit::{
    Button, ButtonVariant, ControlSize, Kit, Link, LinkUnderline, LinkVariant, SegmentedControl, Switch,
};

use crate::settings::{BITRATES, FRAME_RATES, Prefer, QUALITY_LABELS};
use crate::state::{State, Tablet};

use super::layout::{card, hairline, section, setting_row, stacked_row, switch_kit, toggle_row};

pub fn display_section(s: &State, k: &Kit) -> El {
    let settings = &s.settings;
    let caption = display_caption(s).unwrap_or_else(|| "How large text and windows appear on the tablet.".to_owned());
    let size = SegmentedControl::new(&["More space", "Balanced", "Larger text", "Largest"], Some(settings.scale_index()))
        .label("Size")
        .width(None)
        .on_pick(|s: &mut State, index, _| s.set_scale(index))
        .build(k)
        .key("scale-control");
    let position = SegmentedControl::new(&["Remember", "Left", "Right"], Some(settings.position_index()))
        .label("Position")
        .fit()
        .on_pick(|s: &mut State, index, _| s.set_position(index))
        .build(k)
        .key("position-control");
    let body = card(k)
        .key("display-card")
        .child(stacked_row(k, "size-row", "Size", Some(&caption), size))
        .child(hairline(k))
        .child(setting_row(
            k,
            "position-row",
            "Position",
            Some("Which side of your main screen the tablet sits on."),
            position,
        ));
    section(k, "display", "Display", body)
}

/// What the tablet shows at the chosen scale: its screen size divided by the scale.
pub fn display_caption(s: &State) -> Option<String> {
    let client = s.client.as_ref()?;
    if client.width_px == 0 || client.height_px == 0 {
        return None;
    }
    let width = (client.width_px as f32 / s.settings.scale).round() as u32;
    let height = (client.height_px as f32 / s.settings.scale).round() as u32;
    Some(format!("Looks like {width} × {height}"))
}

pub fn streaming_section(s: &State, k: &Kit) -> El {
    let settings = &s.settings;
    let frame_rates: Vec<String> = FRAME_RATES.iter().map(|fps| fps.to_string()).collect();
    let fps = SegmentedControl::new(&frame_rates, Some(settings.fps_index()))
        .label("Frame rate")
        .width(Some(168.0))
        .on_pick(|s: &mut State, index, _| s.set_fps(index))
        .build(k)
        .key("fps-control");
    let quality = SegmentedControl::new(&QUALITY_LABELS, Some(settings.bitrate_index()))
        .label("Quality")
        .width(None)
        .on_pick(|s: &mut State, index, _| s.set_bitrate(index))
        .build(k)
        .key("quality-control");
    let priority = SegmentedControl::new(&["Sharpness", "Smoothness"], Some(settings.prefer_index()))
        .label("Priority")
        .width(Some(200.0))
        .on_pick(|s: &mut State, index, _| s.set_prefer(index))
        .build(k)
        .key("priority-control");
    let quality_caption =
        format!("{} Mbps · Higher bitrate looks sharper on fast links.", BITRATES[settings.bitrate_index()]);
    let priority_caption = match settings.prefer {
        Prefer::Sharpness => "Keep native resolution first.",
        Prefer::Smoothness => "Keep target frame rate first.",
    };
    let body = card(k)
        .key("streaming-card")
        .child(setting_row(
            k,
            "fps-row",
            "Frame rate",
            Some("Frames per second. Higher is smoother."),
            fps,
        ))
        .child(hairline(k))
        .child(stacked_row(k, "quality-row", "Quality", Some(&quality_caption), quality))
        .child(hairline(k))
        .child(setting_row(k, "priority-row", "Priority", Some(priority_caption), priority))
        .child(hairline(k))
        .child(toggle_row(
            k,
            "idle-row",
            "Exact pixels when still",
            Some("Once the screen stops changing, the tablet shows the computer's exact pixels."),
            settings.idle_refresh,
            State::toggle_idle_refresh,
        ))
        .child(hairline(k))
        .child(toggle_row(
            k,
            "dynamic-resolution-row",
            "Lower resolution during motion",
            Some("Faster and smoother while things move. Still screens stay pixel-exact."),
            settings.dynamic_resolution,
            State::toggle_dynamic_resolution,
        ))
        .child(hairline(k))
        .child(toggle_row(
            k,
            "regions-row",
            "Exact UI updates",
            Some("Typing, hovers and menus arrive as exact pixels instead of video."),
            settings.regions,
            State::toggle_regions,
        ))
        .child(hairline(k))
        .child(toggle_row(
            k,
            "front-buffer-row",
            "Low-latency present",
            Some("Draws straight into the tablet's screen buffer where the device supports it."),
            settings.front_buffer,
            State::toggle_front_buffer,
        ))
        .child(hairline(k))
        .child(toggle_row(
            k,
            "high-refresh-row",
            "120 Hz for small updates (experimental)",
            Some("Typing and menus arrive sooner. Moving content stays at the normal rate."),
            settings.high_refresh,
            State::toggle_high_refresh,
        ));
    section(k, "streaming", "Streaming", body)
}

pub fn general_section(s: &State, k: &Kit) -> Option<El> {
    let status = s.login_item?;
    if matches!(status, LoginItemStatus::NotFound | LoginItemStatus::Unsupported) {
        return None;
    }
    let enabled = status.is_enabled();
    let subtitle = if status == LoginItemStatus::RequiresApproval {
        let hint = if crate::paths::THIS_OS.is_windows() {
            "Enable Sidetab in Task Manager → Startup apps"
        } else {
            "Allow Sidetab in System Settings → Login Items"
        };
        Link::new(hint)
            .variant(LinkVariant::Accent)
            .underline(LinkUnderline::Hover)
            .control_size(ControlSize::Small)
            .truncate()
            .on_press(|s: &mut State| s.open_login_settings())
            .build(k)
            .key("login-item-approval-link")
            .self_start()
    } else {
        text("Start Sidetab automatically when you sign in.")
            .font(k.ty.small)
            .color(k.c.text_muted)
            .wrap()
            .w_full()
    };
    let row = row()
        .key("login-item-row")
        .w_full()
        .min_h(52.0)
        .px(16.0)
        .py(8.0)
        .gap(16.0)
        .center_y()
        .justify_between()
        .child(
            col()
                .gap(2.0)
                .grow(1.0)
                .min_w(0.0)
                .child(text("Open at login").font(k.ty.body_medium).color(k.c.text_base))
                .child(subtitle),
        )
        .child(
            Switch::new(enabled)
                .label("Open at login")
                .hide_label()
                .on_toggle(move |s: &mut State| s.set_login_item(!enabled))
                .build(&switch_kit(k))
                .key("login-item-switch"),
        );
    Some(section(k, "general", "General", card(k).key("general-card").child(row)))
}

pub fn about_section(s: &State, k: &Kit) -> El {
    let version = text(format!("Version {}", env!("CARGO_PKG_VERSION")))
        .key("version")
        .font(k.ty.body)
        .color(k.c.text_muted);
    let mut body = card(k)
        .key("about-card")
        .child(setting_row(k, "version-row", "Sidetab", None, version));
    if s.apk.is_some()
        && let Tablet::Found { model, installed, installing } = &s.tablet
    {
        let description = if *installing {
            format!("Installing on {model}…")
        } else if !installed {
            format!("Not installed on {model}.")
        } else {
            format!("Installed on {model} over USB.")
        };
        let button = if *installing {
            Button::new("Installing…")
                .variant(ButtonVariant::Neutral)
                .control_size(ControlSize::Large)
                .disabled(true)
                .build(k)
        } else if !installed {
            Button::new("Install tablet app")
                .variant(ButtonVariant::Neutral)
                .control_size(ControlSize::Large)
                .on_press(|s: &mut State| s.install_tablet_app())
                .build(k)
        } else {
            Button::new("Reinstall")
                .variant(ButtonVariant::Neutral)
                .control_size(ControlSize::Large)
                .on_press(|s: &mut State| s.install_tablet_app())
                .build(k)
        };
        body = body.child(hairline(k)).child(setting_row(
            k,
            "tablet-app-row",
            "Tablet app",
            Some(&description),
            button.key("install-tablet-app"),
        ));
    }
    section(k, "about", "About", body)
}
