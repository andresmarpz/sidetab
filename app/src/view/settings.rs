//! Settings: the Display, Connection, General and About groups, as a page pushed from the gear.

use rune::{El, LoginItemStatus, col, row, text};
use rune_kit::{
    Button, ButtonVariant, ControlSize, Kit, Link, LinkUnderline, LinkVariant, SegmentedControl, Switch, TextInput,
};

use crate::settings::{BITRATES, FRAME_RATES, QUALITY_LABELS};
use crate::state::{EngineState, State, Tablet};

use super::layout::{card, hairline, section, setting_row, switch_kit, toggle_row};

/// Where the tablet app comes from when this build carries no APK to install.
const TABLET_APP_URL: &str = "https://play.google.com/store/apps/details?id=com.andresmarpz.sidetab";
const ROW_HEIGHT: f32 = 60.0;

pub fn display_section(s: &State, k: &Kit) -> El {
    section(k, "display", "Display", display_card(s, k, false))
}

/// Home shows Size and Frame rate; Settings adds Quality.
fn display_card(s: &State, k: &Kit, with_quality: bool) -> El {
    let settings = &s.settings;
    let size = SegmentedControl::new(&["More space", "Balanced", "Larger text", "Largest"], Some(settings.scale_index()))
        .label("Size")
        .width(None)
        .on_pick(|s: &mut State, index, _| s.set_scale(index))
        .build(k)
        .key("scale-control");
    let frame_rates: Vec<String> = FRAME_RATES.iter().map(|fps| fps.to_string()).collect();
    let fps = SegmentedControl::new(&frame_rates, Some(settings.fps_index()))
        .label("Frame rate")
        .fit()
        .on_pick(|s: &mut State, index, _| s.set_fps(index))
        .build(k)
        .key("fps-control");
    let mut body = card(k)
        .key("display-card")
        .child(control_row(k, "size-row", "Size", display_caption(s), size))
        .child(hairline(k))
        .child(setting_row(k, "fps-row", "Frame rate", None, fps).min_h(ROW_HEIGHT));
    if with_quality {
        let quality = SegmentedControl::new(&QUALITY_LABELS, Some(settings.bitrate_index()))
            .label("Quality")
            .width(None)
            .on_pick(|s: &mut State, index, _| s.set_bitrate(index))
            .build(k)
            .key("quality-control");
        let bitrate = format!("{} Mbps", BITRATES[settings.bitrate_index()]);
        body = body
            .child(hairline(k))
            .child(control_row(k, "quality-row", "Quality", Some(bitrate), quality));
    }
    body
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

pub fn connection_section(s: &State, k: &Kit) -> El {
    let body = card(k)
        .key("connection-card")
        .child(rename_row(s, k))
        .child(hairline(k))
        .child(pair_row(k))
        .child(hairline(k))
        .child(tablet_app_row(s, k));
    section(k, "connection", "Connection", body)
}

fn rename_row(s: &State, k: &Kit) -> El {
    let label = crate::paths::THIS_OS.computer_label();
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
        return col()
            .key("computer-rename")
            .w_full()
            .px(16.0)
            .py(12.0)
            .gap(10.0)
            .child(text(label).font(k.ty.body_medium).color(k.c.text_base))
            .child(editor);
    }
    let rename = Button::new("Rename")
        .variant(ButtonVariant::Neutral)
        .control_size(ControlSize::Large)
        .on_press(|s: &mut State| s.begin_rename())
        .build(k)
        .key("rename-computer");
    setting_row(k, "computer-row", label, Some(s.computer_name()), rename).min_h(ROW_HEIGHT)
}

fn pair_row(k: &Kit) -> El {
    let button = Button::new("Show QR code")
        .variant(ButtonVariant::Neutral)
        .control_size(ControlSize::Large)
        .on_press(|s: &mut State| s.request_pair_qr())
        .build(k)
        .key("pair-qr-button");
    setting_row(k, "pair-qr-row", "Pair over Wi-Fi", None, button).min_h(ROW_HEIGHT)
}

fn tablet_app_row(s: &State, k: &Kit) -> El {
    let version = env!("CARGO_PKG_VERSION");
    let read_only = Button::new("Get the app…")
        .variant(ButtonVariant::Neutral)
        .control_size(ControlSize::Large)
        .on_press(|_: &mut State| crate::state::open_url(TABLET_APP_URL))
        .build(k)
        .key("get-tablet-app");
    let install = |label: &str| {
        Button::new(label)
            .variant(ButtonVariant::Neutral)
            .control_size(ControlSize::Large)
            .on_press(|s: &mut State| s.install_tablet_app())
            .build(k)
            .key("install-tablet-app")
    };
    let (note, button) = match &s.tablet {
        Tablet::Found { model, installing: true, .. } => {
            (Some(format!("Installing on {model}…")), disabled_button(k))
        }
        Tablet::Found { model, installed: true, .. } => (
            Some(format!("Version {version} on {model}")),
            if s.apk.is_some() { install("Reinstall") } else { read_only },
        ),
        Tablet::Found { model, installed: false, .. } => (
            Some(format!("Not installed on {model}")),
            if s.apk.is_some() { install("Install") } else { read_only },
        ),
        _ => (tablet_name(s).map(|name| format!("Version {version} on {name}")), read_only),
    };
    setting_row(k, "tablet-app-row", "Tablet app", note.as_deref(), button).min_h(ROW_HEIGHT)
}

fn disabled_button(k: &Kit) -> El {
    Button::new("Installing…")
        .variant(ButtonVariant::Neutral)
        .control_size(ControlSize::Large)
        .disabled(true)
        .build(k)
        .key("install-tablet-app")
}

/// The tablet the version line names: the attached one first, then the streaming one, then the
/// first paired tablet.
fn tablet_name(s: &State) -> Option<String> {
    match &s.tablet {
        Tablet::Found { model, .. } => Some(model.clone()),
        _ => s
            .client
            .as_ref()
            .map(|client| client.device.clone())
            .or_else(|| s.tablets.first().map(|tablet| tablet.name.clone())),
    }
}

pub fn general_section(s: &State, k: &Kit) -> Option<El> {
    let mut body = card(k).key("general-card");
    let mut first = true;
    #[cfg(target_os = "macos")]
    let dock_row = toggle_row(k, "dock-row", "Hide Dock icon when closed", None, false, State::toggle_dock_icon)
        .min_h(ROW_HEIGHT);
    if let Some(login) = login_row(s, k) {
        body = body.child(login);
        first = false;
    }
    let menu = menu_bar_row(k);
    if !first {
        body = body.child(hairline(k));
    }
    body = body.child(menu);
    #[cfg(target_os = "macos")]
    {
        body = body.child(hairline(k)).child(dock_row);
    }
    Some(section(k, "general", "General", body))
}

fn login_row(s: &State, k: &Kit) -> Option<El> {
    let status = s.login_item?;
    if matches!(status, LoginItemStatus::NotFound | LoginItemStatus::Unsupported) {
        return None;
    }
    let enabled = status.is_enabled();
    let mut copy = col()
        .gap(2.0)
        .grow(1.0)
        .min_w(0.0)
        .child(text("Open at login").font(k.ty.body_medium).color(k.c.text_base));
    if status == LoginItemStatus::RequiresApproval {
        copy = copy.child(
            Link::new("Needs approval")
                .variant(LinkVariant::Accent)
                .underline(LinkUnderline::Hover)
                .control_size(ControlSize::Small)
                .on_press(|s: &mut State| s.open_login_settings())
                .build(k)
                .key("login-item-approval-link")
                .self_start(),
        );
    }
    Some(
        row()
            .key("login-item-row")
            .w_full()
            .min_h(ROW_HEIGHT)
            .px(16.0)
            .py(8.0)
            .gap(16.0)
            .center_y()
            .justify_between()
            .child(copy)
            .child(
                Switch::new(enabled)
                    .label("Open at login")
                    .hide_label()
                    .on_toggle(move |s: &mut State| s.set_login_item(!enabled))
                    .build(&switch_kit(k))
                    .key("login-item-switch"),
            ),
    )
}

/// There is no saved menu bar or Dock preference yet, so these switches show the design's default
/// and their handlers store nothing.
fn menu_bar_row(k: &Kit) -> El {
    toggle_row(k, "menu-bar-row", "Show in menu bar", None, crate::tray::visible(), State::toggle_menu_bar).min_h(ROW_HEIGHT)
}

/// Engine switches the v2 design has no other place for: how the stream is encoded and presented.
pub fn advanced_section(s: &State, k: &Kit) -> El {
    let settings = &s.settings;
    let body = card(k)
        .key("advanced-card")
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
    section(k, "advanced", "Advanced", body)
}

pub fn about_section(s: &State, k: &Kit) -> El {
    let details = col()
        .gap(2.0)
        .grow(1.0)
        .min_w(0.0)
        .child(text("Sidetab").font(k.ty.body_medium).color(k.c.text_base))
        .child(
            text(about_status(s))
                .key("about-status")
                .font(k.ty.small)
                .color(k.c.text_muted)
                .wrap()
                .w_full(),
        );
    let version = text(format!("Version {}", env!("CARGO_PKG_VERSION")))
        .key("version")
        .font(k.ty.body)
        .color(k.c.text_muted);
    let body = card(k).key("about-card").child(
        row()
            .key("about-row")
            .w_full()
            .min_h(ROW_HEIGHT)
            .px(16.0)
            .py(12.0)
            .gap(16.0)
            .center_y()
            .justify_between()
            .child(details)
            .child(version),
    );
    section(k, "about", "About", body)
}

fn about_status(s: &State) -> String {
    let engine = match &s.engine {
        EngineState::Starting => "Starting engine",
        EngineState::Ready => "Engine ready",
        EngineState::Missing => "Engine missing",
        EngineState::Cooling { .. } => "Restarting engine",
        EngineState::Failed(_) => "Engine stopped",
    };
    if s.display.is_some() {
        format!("{engine} · Virtual display {} Hz", s.settings.fps)
    } else {
        engine.to_owned()
    }
}

pub fn page_sections(s: &State, k: &Kit) -> Vec<El> {
    let mut out = vec![section(k, "display", "Display", display_card(s, k, true)), connection_section(s, k)];
    out.extend(general_section(s, k));
    out.push(advanced_section(s, k));
    out.push(about_section(s, k));
    out
}

/// A row whose label and note share a line, with the control under them.
fn control_row(k: &Kit, key: &str, label: &str, note: Option<String>, control: El) -> El {
    let mut head = row()
        .w_full()
        .gap(12.0)
        .center_y()
        .justify_between()
        .child(text(label.to_owned()).font(k.ty.body_medium).color(k.c.text_base));
    if let Some(note) = note {
        head = head.child(text(note).font(k.ty.small).color(k.c.text_muted).shrink());
    }
    col()
        .key(key.to_owned())
        .w_full()
        .min_h(ROW_HEIGHT)
        .px(16.0)
        .py(12.0)
        .gap(10.0)
        .child(head)
        .child(control)
}

impl State {
    /// Shows or hides the tray icon for this session; not saved yet.
    pub fn toggle_menu_bar(&mut self) {
        crate::tray::set_visible(!crate::tray::visible());
    }

    /// No Dock preference is saved yet; the switch keeps the design's default.
    #[cfg(target_os = "macos")]
    pub fn toggle_dock_icon(&mut self) {}
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::nav::Page;
    use crate::settings::Settings;
    use crate::state::{Client, Display, Identity, Transport};
    use rune::{App, AppSpec, Env, Runtime, TextEdit};

    const SIZE: (f32, f32) = (560.0, 1000.0);

    fn runtime() -> Runtime<State> {
        let spec = AppSpec::<State>::new(
            "Sidetab",
            SIZE,
            || {
                let mut state = State::new();
                state.settings = Settings::default();
                state.engine = EngineState::Ready;
                state.identity = Some(Identity { id: "3f9c2a".into(), name: "Ada's MacBook Pro".into() });
                state.client = Some(Client {
                    id: Some("8a41d0".into()),
                    device: "TCL TAB A1 Plus".into(),
                    transport: Transport::Usb,
                    width_px: 2400,
                    height_px: 1600,
                    stream_width_px: 2400,
                    stream_height_px: 1600,
                    fps: 60,
                });
                state.display = Some(Display { width_pt: 1600.0, height_pt: 1067.0 });
                state
            },
            crate::build_view,
        );
        let mut rt = App::new(spec).headless_runtime(SIZE, Env::new(true, 1.0));
        rt.frame(0.0);
        rt
    }

    fn on_settings() -> Runtime<State> {
        let mut rt = runtime();
        rt.update(|state, _| state.page = Page::Settings);
        rt.frame(0.0);
        rt
    }

    fn shows(rt: &Runtime<State>, text: &str) -> bool {
        rt.elements().into_iter().any(|node| node.text.as_deref() == Some(text))
    }

    #[test]
    fn the_gear_opens_settings_and_the_back_chevron_returns_home() {
        let mut rt = runtime();
        assert!(rt.find("open-settings").is_some(), "Home has the gear");
        assert!(rt.find("close-settings").is_none(), "and no back chevron");
        rt.click("open-settings");
        assert_eq!(rt.state.page, Page::Settings);
        assert!(rt.find("open-settings").is_none(), "Settings has no gear");
        assert!(rt.find("close-settings").is_some(), "Settings has the back chevron");
        assert!(shows(&rt, "Settings"), "the titlebar names the page");
        rt.click("close-settings");
        assert_eq!(rt.state.page, Page::Home);
        assert!(rt.find("open-settings").is_some(), "Home is back");
    }

    #[test]
    fn onboarding_keeps_a_bare_titlebar() {
        let mut rt = runtime();
        rt.update(|state, _| state.onboarding = Some(crate::nav::Step::Welcome));
        rt.frame(0.0);
        assert!(rt.find("header").is_some(), "the drag band stays");
        assert!(rt.find("open-settings").is_none(), "no gear while onboarding");
        assert!(rt.find("close-settings").is_none(), "no back chevron while onboarding");
        assert!(!shows(&rt, "Sidetab"), "and no title");
    }

    #[test]
    fn the_settings_page_groups_display_connection_general_and_about() {
        let rt = on_settings();
        let (_, display) = rt.find("display-section").expect("Display");
        let (_, connection) = rt.find("connection-section").expect("Connection");
        let (_, general) = rt.find("general-section").expect("General");
        let (_, about) = rt.find("about-section").expect("About");
        assert!(display < connection, "Display first");
        assert!(connection < general, "then Connection");
        let (_, advanced) = rt.find("advanced-section").expect("Advanced");
        assert!(general < advanced, "then General");
        assert!(advanced < about, "then Advanced and About");
        for key in [
            "scale-control",
            "fps-control",
            "quality-control",
            "computer-row",
            "pair-qr-row",
            "tablet-app-row",
            "menu-bar-row-switch",
            "dynamic-resolution-row-switch",
            "regions-row-switch",
            "front-buffer-row-switch",
            "high-refresh-row-switch",
            "about-row",
        ] {
            assert!(rt.find(key).is_some(), "{key} is on the page");
        }
        assert!(rt.find("login-item-row").is_none(), "no login row until the OS answers");
        #[cfg(target_os = "macos")]
        assert!(rt.find("dock-row-switch").is_some(), "the Dock switch on macOS");
        for gone in ["position-row", "priority-row", "idle-row", "streaming-card"] {
            assert!(rt.find(gone).is_none(), "{gone} is gone");
        }
    }

    #[test]
    fn the_advanced_switches_flip_the_engine_settings() {
        let mut rt = on_settings();
        let before = rt.state.settings.clone();
        for key in ["dynamic-resolution-row-switch", "regions-row-switch", "front-buffer-row-switch", "high-refresh-row-switch"] {
            rt.click(key);
            rt.frame(0.0);
        }
        let after = &rt.state.settings;
        assert_eq!(after.dynamic_resolution, !before.dynamic_resolution, "motion resolution flips");
        assert_eq!(after.regions, !before.regions, "exact UI updates flips");
        assert_eq!(after.front_buffer, !before.front_buffer, "low-latency present flips");
        assert_eq!(after.high_refresh, !before.high_refresh, "120 Hz flips");
    }

    #[test]
    fn home_shows_size_and_frame_rate_without_quality() {
        let rt = runtime();
        assert!(rt.find("scale-control").is_some(), "Size is on Home");
        assert!(rt.find("fps-control").is_some(), "so is Frame rate");
        assert!(rt.find("quality-control").is_none(), "Quality lives on Settings");
    }

    #[test]
    fn the_size_row_shows_the_points_at_the_chosen_scale() {
        let mut rt = on_settings();
        assert!(shows(&rt, "Looks like 1200 × 800"), "the default scale caps the screen");
        rt.update(|state, _| state.set_scale(0));
        rt.frame(0.0);
        assert!(shows(&rt, "Looks like 2400 × 1600"), "no scaling shows the full screen");
    }

    #[test]
    fn about_reports_the_engine_and_the_virtual_display_refresh() {
        let rt = on_settings();
        assert!(shows(&rt, "Engine ready · Virtual display 60 Hz"), "engine and refresh");
        assert!(shows(&rt, concat!("Version ", env!("CARGO_PKG_VERSION"))), "the version on the right");
    }

    #[test]
    fn settings_pairs_over_wifi_with_the_qr_sheet() {
        let mut rt = on_settings();
        rt.click("pair-qr-button");
        assert!(rt.find("qr-pair-dialog").is_some(), "Show QR code opens the pairing sheet");
    }

    #[test]
    fn the_computer_name_renames_in_place_on_settings() {
        let mut rt = on_settings();
        assert!(rt.find("computer-row").is_some(), "the name has a row");
        rt.click("rename-computer");
        assert!(rt.state.renaming, "Rename opens the editor");
        assert!(rt.find("computer-name-input").is_some(), "with the name in a field");
        assert!(rt.find("computer-row").is_none(), "the row is replaced");
        rt.update(|state, _| state.rename_edit = TextEdit::new("Ada's Laptop"));
        rt.click("rename-save");
        assert!(!rt.state.renaming, "Save closes the editor");
        assert_eq!(rt.state.computer_name(), "Ada's Laptop", "and takes the new name");
        assert!(rt.find("computer-row").is_some(), "the row comes back");
    }
}
