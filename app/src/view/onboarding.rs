//! First-run onboarding: Welcome → Permissions (macOS) / Driver (Windows) → Get the app →
//! Connect (Wi-Fi QR or USB) → Success.

use std::cell::OnceCell;

use rune::{
    Align, Anim, Color, Curve, Cx, Easing, El, Icon, ImageFilter, Spring, TextStyle, Transition, col,
    el, icon, row, text,
};
use rune_kit::{Button, ButtonVariant, ControlSize, Kit, Progress, SegmentedControl, Spinner, Switch};

use crate::nav::{ConnectVia, Step};
use crate::qr::QrImage;
use crate::settings::Position;
use crate::state::{PairQrState, State};

use super::device_art::{self, Model, Screen};
use super::layout::{card, hairline, switch_kit};

const CONTENT_WIDTH: f32 = 440.0;
const QR_SIZE: f32 = 144.0;
const PLAY_STORE_URL: &str = "https://play.google.com/store/apps/details?id=com.andresmarpz.sidetab";
const DRIVER_URL: &str = "https://github.com/VirtualDrivers/Virtual-Display-Driver/releases";

const SCREEN_RECORDING: &str = "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture";
const ACCESSIBILITY: &str = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility";

/// A monitor, for the Screen Recording permission tile (the kit has no such glyph).
static MONITOR: Icon = Icon {
    name: "sidetab-monitor",
    view: 24.0,
    body: r#"<rect x="2.5" y="3.5" width="19" height="13" rx="2" stroke="currentColor" stroke-width="1.5"/><path d="M8.5 20.5h7M12 16.5v4" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>"#,
};

/// A pointer over a frame, for the Accessibility permission tile.
static SELECT_ELEMENT: Icon = Icon {
    name: "sidetab-select-element",
    view: 24.0,
    body: r#"<path d="M20.5 11V5.5a2 2 0 0 0-2-2h-13a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h5.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/><path d="m12 12.5 8 3.5-3.5 1.5-1.5 3.5-3-8.5Z" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/>"#,
};

pub fn view(s: &State, step: Step, k: &Kit, _cx: &mut Cx<State>) -> El {
    let page = match step {
        Step::Welcome => welcome(k, s.onboarding_entered),
        Step::Permissions => permissions(s, k),
        Step::Driver => driver(s, k),
        Step::GetApp => get_app(k),
        Step::Connect => connect(s, k),
        Step::Success => success(s, k),
    };
    let enter = Transition::offset(12.0, 0.0).combined(Transition::opacity());
    let exit = Transition::offset(-12.0, 0.0).combined(Transition::opacity());
    let swap = Curve::tween(0.22, Easing::EASE_IN_OUT);
    col()
        .key("onboarding")
        .w_full()
        .grow(1.0)
        .px(40.0)
        .pb(40.0)
        .items_center()
        .child_exit(exit)
        .child(page.transition(enter).transition_motion(swap, swap))
}

/// One step's page: the content at the top, the action and dots pinned to the bottom.
fn page(k: &Kit, key: &str, active: usize, top: f32, body: El, action: El) -> El {
    col()
        .key(key)
        .w_full()
        .max_w(CONTENT_WIDTH)
        .grow(1.0)
        .pt(top)
        .child(body)
        .child(el().grow(1.0).min_h(12.0))
        .child(footer(k, active, action))
}

fn footer(k: &Kit, active: usize, action: El) -> El {
    col()
        .key("onboarding-footer")
        .w_full()
        .items_center()
        .gap(10.0)
        .child(action)
        .child(step_dots(k, active))
}

fn step_dots(k: &Kit, active: usize) -> El {
    let mut dots = row().key("step-dots").gap(8.0).items_center().a11y_hidden();
    for index in 0..4 {
        let dot = if index == active {
            el().size(22.0, 6.0).radius(3.0).fill(k.c.text_base)
        } else {
            el().size(6.0, 6.0).radius(3.0).fill(k.c.text_base.alpha(0.22))
        };
        dots = dots.child(dot.key(format!("step-dot-{index}")).a11y_hidden());
    }
    dots
}

/// The primary button, drawn with `k` but advancing to `next`.
fn advance(label: &str, k: &Kit, next: Step) -> El {
    Button::new(label)
        .variant(ButtonVariant::Contrast)
        .control_size(ControlSize::ExtraLarge)
        .on_press(move |s: &mut State| s.step_onboarding(next))
        .build(k)
        .key("onboarding-primary")
}

fn title_font(k: &Kit) -> TextStyle {
    TextStyle { size: 24.0, line_height: 30.0, ..k.ty.body_medium }
}

fn row_font(k: &Kit) -> TextStyle {
    TextStyle { size: 15.0, line_height: 20.0, ..k.ty.body_medium }
}

fn heading(k: &Kit, step: &str, title: &str) -> El {
    col()
        .w_full()
        .gap(8.0)
        .child(
            text(step.to_owned())
                .key("onboarding-step-label")
                .font(k.ty.ui_medium)
                .color(k.c.text_accent),
        )
        .child(
            text(title.to_owned())
                .key("onboarding-title")
                .font(title_font(k))
                .color(k.c.text_base)
                .wrap(),
        )
}

/// The shared Welcome/Success stage: a laptop with the tablet beside it.
fn stage(k: &Kit, animate: bool) -> El {
    let laptop = device_art::laptop(k, 240.0);
    let laptop = if animate {
        reveal(
            laptop.key("onboarding-laptop"),
            Transition::offset(0.0, 16.0).combined(Transition::opacity()),
            Spring::SMOOTH.into(),
            Spring::SMOOTH.into(),
            0.12,
        )
    } else {
        laptop.key("onboarding-laptop")
    };
    row()
        .key("onboarding-stage")
        .w_full()
        .gap(30.0)
        .items_end()
        .justify_center()
        .child(laptop)
        .child(stage_tablet(k, animate))
}

fn stage_tablet(k: &Kit, animate: bool) -> El {
    let width = 168.0;
    let height = width * device_art::TABLET_ASPECT;
    let off = device_art::tablet(k, width, Screen::Off, Model::Ipad).absolute(0.0, 0.0);
    let lit = device_art::tablet(k, width, Screen::Continues, Model::Ipad).absolute(0.0, 0.0);
    let lit = if animate {
        // The screen lights up once the tablet has arrived.
        reveal(
            lit,
            Transition::opacity(),
            Curve::tween(0.24, Easing::EASE_OUT).into(),
            Curve::tween(0.24, Easing::EASE_OUT).into(),
            0.7,
        )
    } else {
        lit
    };
    let stack = el().key("onboarding-tablet").size(width, height).child(off).child(lit);
    if animate {
        reveal(
            stack,
            Transition::offset(32.0, 0.0).combined(Transition::opacity()),
            Spring::new(0.45, 0.12).into(),
            Spring::new(0.45, 0.12).into(),
            0.36,
        )
    } else {
        stack
    }
}

fn reveal(el: El, effect: Transition, enter: Anim, exit: Anim, delay: f32) -> El {
    el.transition(effect).transition_motion(enter, exit).enter_delay(delay)
}

fn welcome(k: &Kit, entered: bool) -> El {
    // The first frame is the empty page; the next one mounts the entrance so Rune plays it.
    if !entered {
        return page(k, "onboarding-welcome", Step::Welcome.dot(), 94.0, col().w_full(), el());
    }
    let body = col()
        .w_full()
        .child(stage(k, true))
        .child(
            reveal(
                text("Your tablet, as a second screen")
                    .key("onboarding-title")
                    .font(title_font(k))
                    .color(k.c.text_base)
                    .w_full()
                    .align(Align::Center)
                    .mt(44.0),
                Transition::offset(0.0, 8.0).combined(Transition::opacity()),
                Curve::tween(0.28, Easing::ENTER).into(),
                Curve::tween(0.28, Easing::ENTER).into(),
                0.9,
            ),
        );
    let start = if cfg!(target_os = "windows") { Step::Driver } else { Step::Permissions };
    let action = reveal(
        advance("Get started", k, start),
        Transition::offset(0.0, 8.0).combined(Transition::opacity()).combined(Transition::scale(0.96)),
        Spring::SNAPPY.into(),
        Spring::SNAPPY.into(),
        1.02,
    );
    page(k, "onboarding-welcome", Step::Welcome.dot(), 94.0, body, action)
}

fn permissions(s: &State, k: &Kit) -> El {
    let permissions = s.permissions;
    let screen = permissions.is_some_and(|permissions| permissions.screen_recording);
    let accessibility = permissions.is_some_and(|permissions| permissions.accessibility);
    let permissions_card = card(k)
        .key("permissions-card")
        .child(permission_row(
            k,
            "screen-recording",
            "Screen Recording",
            "Shows this Mac on the tablet",
            screen,
            SCREEN_RECORDING,
            &MONITOR,
        ))
        .child(hairline(k))
        .child(permission_row(
            k,
            "accessibility",
            "Accessibility",
            "Lets your pen move the pointer",
            accessibility,
            ACCESSIBILITY,
            &SELECT_ELEMENT,
        ));
    let body = col()
        .w_full()
        .gap(20.0)
        .child(heading(k, "Step 1 of 3", "Permissions"))
        .child(permissions_card);
    page(k, "onboarding-permissions", Step::Permissions.dot(), 40.0, body, advance("Continue", k, Step::GetApp))
}

fn permission_row(
    k: &Kit,
    key: &str,
    label: &str,
    detail: &str,
    granted: bool,
    pane: &'static str,
    glyph: &'static Icon,
) -> El {
    let control = if granted {
        row()
            .key(format!("{key}-allowed"))
            .gap(6.0)
            .center_y()
            .child(icon(&rune_kit::glyphs::CIRCLE_CHECK, 16.0).color(k.c.success.icon).a11y_hidden())
            .child(text("Allowed").font(k.ty.ui).color(k.c.text_muted))
    } else {
        Button::new("Open Settings…")
            .variant(ButtonVariant::Neutral)
            .control_size(ControlSize::Large)
            .on_press(move |_: &mut State| open_privacy(pane))
            .build(k)
            .key(format!("{key}-button"))
    };
    let tile = el()
        .size(32.0, 32.0)
        .radius(8.0)
        .fill(k.c.layer_02)
        .center()
        .a11y_hidden()
        .child(icon(glyph, 18.0).color(k.c.icon_base).a11y_hidden());
    row()
        .key(key.to_owned())
        .w_full()
        .px(16.0)
        .py(12.0)
        .gap(16.0)
        .center_y()
        .justify_between()
        .child(
            row()
                .gap(14.0)
                .grow(1.0)
                .min_w(0.0)
                .center_y()
                .child(tile)
                .child(
                    col()
                        .gap(2.0)
                        .grow(1.0)
                        .min_w(0.0)
                        .child(text(label.to_owned()).font(row_font(k)).color(k.c.text_base).wrap())
                        .child(text(detail.to_owned()).font(k.ty.ui).color(k.c.text_muted).wrap().w_full()),
                ),
        )
        .child(control)
}

/// Opens a macOS privacy pane. The step exists only on macOS; elsewhere it is a no-op.
fn open_privacy(pane: &'static str) {
    #[cfg(target_os = "macos")]
    crate::state::open_privacy_pane(pane);
    #[cfg(not(target_os = "macos"))]
    let _ = pane;
}

fn driver(s: &State, k: &Kit) -> El {
    let installed = s.driver.as_ref().is_some_and(|driver| driver.installed);
    let url = s.driver.as_ref().and_then(|driver| driver.url.clone()).unwrap_or_else(|| DRIVER_URL.to_owned());
    let control = if installed {
        row()
            .key("driver-installed")
            .gap(6.0)
            .center_y()
            .child(icon(&rune_kit::glyphs::CIRCLE_CHECK, 16.0).color(k.c.success.icon).a11y_hidden())
            .child(text("Installed").font(k.ty.ui).color(k.c.text_muted))
    } else {
        Button::new("Get driver")
            .variant(ButtonVariant::Neutral)
            .control_size(ControlSize::Large)
            .on_press(move |_: &mut State| crate::state::open_url(&url))
            .build(k)
            .key("onboarding-get-driver")
    };
    let mut driver_card = card(k).key("driver-card").child(
        row()
            .w_full()
            .px(16.0)
            .py(12.0)
            .gap(16.0)
            .center_y()
            .justify_between()
            .child(
                col()
                    .gap(2.0)
                    .grow(1.0)
                    .min_w(0.0)
                    .child(text("Virtual Display Driver").font(row_font(k)).color(k.c.text_base))
                    .child(
                        text(if installed { "Installed" } else { "Not installed" })
                            .key("driver-status")
                            .font(k.ty.ui)
                            .color(k.c.text_muted),
                    ),
            )
            .child(control),
    );
    if !installed {
        driver_card = driver_card.child(hairline(k)).child(
            col()
                .w_full()
                .px(16.0)
                .py(14.0)
                .gap(10.0)
                .child(
                    text("Waiting for the installer…")
                        .key("driver-waiting")
                        .font(k.ty.ui)
                        .color(k.c.text_base),
                )
                .child(Progress::new(None).build(k).label("Waiting for the installer")),
        );
    }
    let body = col()
        .w_full()
        .gap(20.0)
        .child(heading(k, "Step 1 of 3", "Add a virtual display"))
        .child(driver_card)
        .child(
            text("No restart needed.")
                .key("driver-restart-note")
                .font(k.ty.ui)
                .color(k.c.text_muted)
                .pl(2.0),
        );
    page(k, "onboarding-driver", Step::Driver.dot(), 40.0, body, advance("Continue", k, Step::GetApp))
}

fn get_app(k: &Kit) -> El {
    let body = col()
        .w_full()
        .gap(20.0)
        .child(heading(k, "Step 2 of 3", "Get Sidetab on your tablet"))
        .child(
            card(k).key("get-app-card").child(
                row()
                    .w_full()
                    .padding(20.0)
                    .gap(24.0)
                    .center_y()
                    .child(play_store_code(k))
                    .child(
                        col()
                            .gap(6.0)
                            .grow(1.0)
                            .min_w(0.0)
                            .child(
                                text("Scan with the tablet's camera")
                                    .key("get-app-scan")
                                    .font(row_font(k))
                                    .color(k.c.text_base)
                                    .wrap()
                                    .w_full(),
                            )
                            .child(
                                text("Or search “Sidetab” in Google Play.")
                                    .key("get-app-search")
                                    .font(k.ty.ui)
                                    .color(k.c.text_muted)
                                    .wrap()
                                    .w_full(),
                            ),
                    ),
            ),
        );
    page(k, "onboarding-get-app", Step::GetApp.dot(), 40.0, body, advance("Continue", k, Step::Connect))
}

/// The Play Store link as a crisp QR code, encoded once per UI thread.
fn play_store_code(k: &Kit) -> El {
    thread_local! {
        static IMAGE: OnceCell<Option<QrImage>> = const { OnceCell::new() };
    }
    IMAGE.with(|image| match image.get_or_init(|| QrImage::encode(PLAY_STORE_URL).ok()) {
        Some(image) => qr_image(image, "onboarding-qr-code", "Google Play link QR code"),
        None => qr_slot(k, "No QR code.", k.c.text_muted),
    })
}

fn qr_image(image: &QrImage, key: &str, label: &str) -> El {
    el()
        .key(key.to_owned())
        .size(QR_SIZE, QR_SIZE)
        .radius(12.0)
        .fill(Color::WHITE)
        .pixels(image.pixels())
        .image_filter(ImageFilter::Nearest)
        .role("img")
        .label(label.to_owned())
}

fn qr_slot(k: &Kit, message: &str, color: Color) -> El {
    col()
        .key("onboarding-qr-slot")
        .size(QR_SIZE, QR_SIZE)
        .radius(12.0)
        .fill(k.c.bg_deep)
        .border(1.0, k.c.border_base)
        .padding(12.0)
        .center()
        .child(text(message.to_owned()).font(k.ty.small_medium).color(color).wrap().align(Align::Center))
}

fn connect(s: &State, k: &Kit) -> El {
    let control = SegmentedControl::new(&["Wi-Fi", "USB"], Some(s.connect_via.index()))
        .label("Connection")
        .width(None)
        .on_pick(|s: &mut State, index, _| s.set_connect_via(ConnectVia::from_index(index)))
        .build(k)
        .key("connect-via-control");
    let body = col()
        .w_full()
        .gap(16.0)
        .child(heading(k, "Step 3 of 3", "Connect your tablet"))
        .child(control)
        .child(match s.connect_via {
            ConnectVia::Wifi => wifi_card(s, k),
            ConnectVia::Usb => usb_card(s, k),
        });
    let later = Button::new("Connect later")
        .variant(ButtonVariant::GhostMuted)
        .control_size(ControlSize::Large)
        .on_press(|s: &mut State| s.finish_onboarding())
        .build(k)
        .key("onboarding-connect-later");
    page(k, "onboarding-connect", Step::Connect.dot(), 40.0, body, later)
}

fn wifi_card(s: &State, k: &Kit) -> El {
    let (code, address) = match &s.onboarding_qr {
        PairQrState::Ready(qr) => {
            let secs = s.onboarding_qr_remaining_secs().unwrap_or(0);
            let clock = format!("{}:{:02}", secs / 60, secs % 60);
            let place = qr
                .addresses
                .first()
                .map(|address| format!("{address}:{}", qr.port))
                .unwrap_or_else(|| qr.uri.clone());
            (qr_image(&qr.image, "onboarding-qr-code", "Pairing QR code"), format!("{place} · expires in {clock}"))
        }
        PairQrState::Loading | PairQrState::Idle => {
            (qr_slot(k, "Making a code…", k.c.text_faint), "Making a code…".to_owned())
        }
        PairQrState::Expired { .. } => (qr_slot(k, "This code expired.", k.c.text_muted), "This code expired".to_owned()),
        PairQrState::Error(message) => {
            (qr_slot(k, message, k.c.danger.fg), "No code to show".to_owned())
        }
    };
    let mut card = card(k).key("connect-card").child(
        row()
            .w_full()
            .padding(20.0)
            .gap(24.0)
            .center_y()
            .child(code)
            .child(
                col()
                    .gap(6.0)
                    .grow(1.0)
                    .min_w(0.0)
                    .child(
                        text("Scan from Sidetab on the tablet")
                            .key("connect-scan")
                            .font(row_font(k))
                            .color(k.c.text_base)
                            .wrap()
                            .w_full(),
                    )
                    .child(
                        text("Both need to be on the same network.")
                            .key("connect-network")
                            .font(k.ty.text_xsmall)
                            .color(k.c.text_muted)
                            .wrap()
                            .w_full(),
                    ),
            ),
    );
    card = card.child(hairline(k)).child(
        row()
            .w_full()
            .px(20.0)
            .py(10.0)
            .gap(12.0)
            .center_y()
            .justify_between()
            .child(
                text(address)
                    .key("onboarding-connect-address")
                    .font(k.ty.ui.features("'tnum' 1"))
                    .color(k.c.text_muted)
                    .wrap(),
            )
            .child(
                Button::new("New code")
                    .variant(ButtonVariant::Ghost)
                    .control_size(ControlSize::Large)
                    .on_press(|s: &mut State| s.request_onboarding_qr())
                    .build(k)
                    .key("onboarding-new-code"),
            ),
    );
    card
}

fn usb_card(s: &State, k: &Kit) -> El {
    let status = match &s.usb_notice {
        Some(notice) => row()
            .key("onboarding-usb-status")
            .w_full()
            .px(20.0)
            .py(14.0)
            .gap(10.0)
            .items_start()
            .child(icon(&rune_kit::glyphs::WARNING, 14.0).color(k.c.warning.icon).mt(2.0).a11y_hidden())
            .child(text(notice.clone()).font(k.ty.ui).color(k.c.warning.fg).wrap().w_full()),
        None => row()
            .key("onboarding-usb-status")
            .w_full()
            .px(20.0)
            .py(14.0)
            .gap(10.0)
            .center_y()
            .child(Spinner::new().size(16.0).build(k))
            .child(text("Looking for a tablet on USB…").font(k.ty.ui).color(k.c.text_muted)),
    };
    card(k)
        .key("usb-card")
        .child(
            col()
                .w_full()
                .padding(20.0)
                .gap(4.0)
                .child(text("Plug the tablet into this Mac").font(row_font(k)).color(k.c.text_base))
                .child(
                    text("Open Sidetab on the tablet and allow this Mac.")
                        .font(k.ty.ui)
                        .color(k.c.text_muted)
                        .wrap()
                        .w_full(),
                ),
        )
        .child(hairline(k))
        .child(status)
}

fn success(s: &State, k: &Kit) -> El {
    let tablet = s
        .client
        .as_ref()
        .map(|client| client.device.clone())
        .or_else(|| s.tablets.first().map(|tablet| tablet.name.clone()))
        .unwrap_or_else(|| "Your tablet".to_owned());
    let side = if s.settings.position == Position::Left { "left" } else { "right" };
    let title = text("You're all set")
        .key("onboarding-title")
        .font(title_font(k))
        .color(k.c.text_base)
        .w_full()
        .align(Align::Center);
    let detail = text(format!("{tablet} is to the {side} of this Mac."))
        .key("onboarding-success-detail")
        .font(k.ty.ui)
        .color(k.c.text_muted)
        .w_full()
        .align(Align::Center);
    let login = s.login_item.is_some_and(|status| status.is_enabled());
    let login_switch = Switch::new(login)
        .label("Open at login")
        .hide_label()
        .on_toggle(move |s: &mut State| s.set_login_item(!login))
        .build(&switch_kit(k))
        .key("login-item-switch");
    let menu_bar_switch = Switch::new(true)
        .label("Show in menu bar")
        .hide_label()
        .build(&switch_kit(k))
        .key("menu-bar-switch");
    let preferences = card(k)
        .key("success-card")
        .child(preference_row(k, "login-item-row", "Open at login", login_switch))
        .child(hairline(k))
        .child(preference_row(k, "menu-bar-row", "Show in menu bar", menu_bar_switch));
    let body = col()
        .w_full()
        .child(stage(k, false))
        .child(col().w_full().gap(6.0).mt(44.0).child(title).child(detail))
        .child(preferences.mt(24.0));
    let action = Button::new("Open Sidetab")
        .variant(ButtonVariant::Contrast)
        .control_size(ControlSize::ExtraLarge)
        .on_press(|s: &mut State| s.finish_onboarding())
        .build(k)
        .key("onboarding-primary");
    page(k, "onboarding-success", Step::Success.dot(), 94.0, body, action)
}

fn preference_row(k: &Kit, key: &str, label: &str, switch: El) -> El {
    row()
        .key(key.to_owned())
        .w_full()
        .min_h(56.0)
        .px(16.0)
        .py(8.0)
        .gap(16.0)
        .center_y()
        .justify_between()
        .child(text(label.to_owned()).font(row_font(k)).color(k.c.text_base))
        .child(switch)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::state::{PairQr, Permissions};
    use rune::{Env, Runtime};
    use std::time::Instant;

    fn runtime(step: Step, scene: impl FnOnce(&mut State)) -> Runtime<State> {
        let mut state = State::new();
        state.settings = crate::settings::Settings::default();
        state.start_onboarding(step);
        state.onboarding_entered = true;
        scene(&mut state);
        let mut rt = Runtime::new(state, crate::build_view, (520.0, 720.0), Env::new(true, 1.0));
        rt.frame(0.0);
        rt
    }

    fn text_of(rt: &Runtime<State>, key: &str) -> String {
        rt.elements()
            .into_iter()
            .find(|node| node.key.as_deref() == Some(key))
            .and_then(|node| node.text)
            .unwrap_or_else(|| panic!("no text at {key}"))
    }

    #[test]
    fn headless_runs_start_on_home() {
        assert!(State::new().onboarding.is_none(), "tests and snapshots never open onboarding");
    }

    #[test]
    fn every_step_draws_its_own_screen() {
        let cases = [
            (Step::Welcome, "onboarding-welcome"),
            (Step::Permissions, "onboarding-permissions"),
            (Step::Driver, "onboarding-driver"),
            (Step::GetApp, "onboarding-get-app"),
            (Step::Connect, "onboarding-connect"),
            (Step::Success, "onboarding-success"),
        ];
        for (step, key) in cases {
            let rt = runtime(step, |_| {});
            assert!(rt.find(key).is_some(), "{step:?} draws {key}");
            assert!(rt.find("onboarding-title").is_some(), "{step:?} has a title");
            assert!(rt.find("step-dots").is_some(), "{step:?} has the footer dots");
        }
    }

    #[test]
    fn the_permissions_card_reports_each_permission() {
        let rt = runtime(Step::Permissions, |state| {
            state.permissions = Some(Permissions { screen_recording: true, accessibility: false });
        });
        assert_eq!(text_of(&rt, "onboarding-step-label"), "Step 1 of 3");
        assert!(rt.find("screen-recording-allowed").is_some(), "granted shows Allowed");
        assert!(rt.find("accessibility-button").is_some(), "missing offers Open Settings");
    }

    #[test]
    fn the_get_app_step_shows_the_play_store_code() {
        let rt = runtime(Step::GetApp, |_| {});
        assert!(rt.find("onboarding-qr-code").is_some(), "the Play Store QR code is drawn");
        assert_eq!(text_of(&rt, "get-app-scan"), "Scan with the tablet's camera");
        assert_eq!(text_of(&rt, "get-app-search"), "Or search “Sidetab” in Google Play.");
    }

    #[test]
    fn the_connect_step_shows_its_code_inline_without_the_sheet() {
        let uri = "sidetab://pair?v=1&id=ab12&a=192.168.1.20&p=7310&t=AAECAwQFBgcICQoLDA0ODw";
        let rt = runtime(Step::Connect, |state| {
            state.onboarding_qr = PairQrState::Ready(PairQr {
                uri: uri.into(),
                addresses: vec!["192.168.1.20".into()],
                port: 7310,
                expires_at: Instant::now() + std::time::Duration::from_secs(292),
                image: QrImage::encode(uri).expect("the sample code encodes"),
            });
        });
        assert!(rt.find("onboarding-qr-code").is_some(), "the code is in the card");
        assert!(rt.find("qr-pair-dialog").is_none(), "the pairing sheet stays closed");
        let address = text_of(&rt, "onboarding-connect-address");
        assert!(address.starts_with("192.168.1.20:7310 · expires in "), "{address}");
    }

    #[test]
    fn the_welcome_entrance_waits_one_frame() {
        let mut state = State::new();
        state.start_onboarding(Step::Welcome);
        assert!(!state.onboarding_entered, "the first frame is the empty page");
        assert!(!state.poll(), "the first frame changes nothing");
        assert!(!state.onboarding_entered, "still empty after the first poll");
        assert!(state.poll(), "the next frame starts the entrance");
        assert!(state.onboarding_entered);
    }

    #[test]
    fn the_launch_frame_is_empty_and_the_next_one_mounts_the_entrance() {
        use rune::{App, AppSpec};
        let spec = AppSpec::<State> {
            poll: Some(crate::poll),
            ..AppSpec::new(
                "Sidetab",
                (520.0, 720.0),
                || {
                    let mut state = State::new();
                    state.settings = crate::settings::Settings::default();
                    state.start_onboarding(Step::Welcome);
                    state
                },
                crate::build_view,
            )
        };
        let mut rt = App::new(spec).headless_runtime((520.0, 720.0), Env::new(true, 1.0));
        rt.frame(0.0);
        assert!(rt.find("onboarding-title").is_none(), "the launch frame is the empty page");
        rt.frame(0.02);
        assert!(rt.find("onboarding-title").is_some(), "the next frame mounts the entrance");
    }

    #[test]
    fn connect_later_finishes_onboarding() {
        let mut rt = runtime(Step::Connect, |_| {});
        rt.click("onboarding-connect-later");
        assert!(rt.state.onboarding.is_none(), "the flow is over");
        assert!(rt.state.settings.onboarded, "and it never shows again");
        assert!(rt.find("status-card").is_some(), "Home is on screen");
        assert!(rt.find("onboarding").is_none(), "no onboarding is left mounted");
    }
}
