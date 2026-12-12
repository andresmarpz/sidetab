//! Sidetab's desktop app: it supervises the display engine and the USB tablet, and shows status
//! and display settings. `cargo run -- --snap out.png` renders the connected look headlessly.

#![forbid(unsafe_code)]
// A release build is a GUI app on Windows: no console window opens beside it from the Start
// menu. Debug builds keep the console for logs.
#![cfg_attr(all(target_os = "windows", not(debug_assertions)), windows_subsystem = "windows")]

mod adb;
mod engine;
mod login;
mod mail;
mod nav;
mod paths;
mod qr;
mod settings;
mod state;
mod tray;
mod view;

use std::time::{Duration, Instant};

use rune::{App, AppSpec, Cx, El, LoginItemStatus, Tx, Waker};

use view::HEADER;

use state::{
    Driver, EngineState, PairedTablet, PairKind, PairQr, PairQrState, PairRequest, Permissions,
    Presence, State, Tablet, Transport,
};

/// The running window, so a pairing request can bring it forward.
static HANDLE: std::sync::OnceLock<rune::AppHandle<State>> = std::sync::OnceLock::new();

/// Brings the window to the front, for a tablet that waits on an answer.
pub fn request_attention() {
    if rune::is_headless() {
        return;
    }
    if let Some(handle) = HANDLE.get() {
        handle.focus();
    }
}

fn build_view(s: &State, cx: &mut Cx<State>) -> El {
    view::view(s, cx)
}

fn build_setup(s: &mut State, waker: Waker) {
    s.setup(waker);
}

fn poll(s: &mut State, _seconds: f64, tx: &mut Tx) -> bool {
    let changed = s.poll();
    tray::sync(s);
    if let Some(wait) = s.liveness_wake() {
        tx.wake_after(wait);
    }
    changed
}

fn on_quit(s: &mut State, _tx: &mut Tx) {
    s.shutdown();
}

fn standby(s: &mut State) {
    s.client = None;
    s.stats = None;
    s.display = None;
    s.clear_presence();
}

fn tablet(id: &str, name: &str, last_seen: Option<&str>) -> PairedTablet {
    PairedTablet { id: id.into(), name: name.into(), last_seen: last_seen.map(str::to_owned) }
}

/// A sample pairing URI for the headless scenes; never shown outside them.
const SAMPLE_QR_URI: &str = "sidetab://pair?v=1&id=0123456789abcdef0123456789abcdef&n=Ada%27s%20MacBook%20Pro&a=192.168.1.42&p=7878&t=AAECAwQFBgcICQoLDA0ODw";

const SCENES: &[(&str, fn(&mut State))] = &[
    ("get-app", |s| s.onboarding = Some(nav::Step::GetApp)),
    ("connected-usb", |_| {}),
    ("connected-wifi", |s| {
        if let Some(client) = &mut s.client {
            client.transport = Transport::Wifi;
        }
    }),
    ("stream-scaled", |s| {
        if let Some(client) = &mut s.client {
            client.stream_width_px = 1920;
            client.stream_height_px = 1280;
        }
    }),
    ("waiting", |s| {
        standby(s);
        s.stats = None;
        s.tablet = Tablet::NoDevice;
    }),
    ("engine-missing", |s| {
        standby(s);
        s.engine = EngineState::Missing;
        s.tablet = Tablet::NoDevice;
        s.permissions = None;
    }),
    ("tablet-offline", |s| {
        standby(s);
        s.tablet = Tablet::Unauthorized;
    }),
    ("tablet-attached", |s| {
        standby(s);
        s.tablet = Tablet::Found { model: "TCL TAB A1 Plus".into(), installed: true, installing: false };
        s.apk = Some(std::path::PathBuf::from("dist/sidetab.apk"));
    }),
    ("tablet-app-missing", |s| {
        standby(s);
        s.tablet = Tablet::Found { model: "TCL TAB A1 Plus".into(), installed: false, installing: false };
        s.apk = Some(std::path::PathBuf::from("dist/sidetab.apk"));
    }),
    ("tablet-app-installing", |s| {
        standby(s);
        s.tablet = Tablet::Found { model: "TCL TAB A1 Plus".into(), installed: false, installing: true };
        s.apk = Some(std::path::PathBuf::from("dist/sidetab.apk"));
    }),
    ("permissions", |s| {
        s.permissions = Some(Permissions { screen_recording: false, accessibility: false });
    }),
    ("engine-failed", |s| {
        standby(s);
        s.engine = EngineState::Failed("Engine stopped (exit 1): address already in use (port 7878)".into());
    }),
    ("engine-cooling", |s| {
        standby(s);
        s.engine = EngineState::Cooling {
            retry_in: 42,
            reason: Some("Engine stopped (exit 1): address already in use (port 7878)".into()),
        };
    }),
    ("engine-silent", |s| s.pretend_engine_silent()),
    ("error", |s| {
        standby(s);
        s.last_error = Some("Engine stopped (exit 1): address already in use (port 7878)".into());
    }),
    ("advanced", |s| {
        s.settings.advanced = true;
    }),
    ("pairing-request", |s| {
        standby(s);
        s.tablet = Tablet::NoDevice;
        s.pair_request = Some(PairRequest {
            id: "8a41d0".into(),
            name: "TCL TAB A1 Plus".into(),
            code: "042 917".into(),
            transport: Transport::Wifi,
            kind: PairKind::Code,
            adb_model: None,
            expires_at: Instant::now() + Duration::from_secs(48),
        });
    }),
    ("pairing-usb", |s| {
        standby(s);
        s.tablet = Tablet::Found { model: "TCL TAB A1 Plus".into(), installed: true, installing: false };
        s.pair_request = Some(PairRequest {
            id: "8a41d0".into(),
            name: "TCL TAB A1 Plus".into(),
            code: String::new(),
            transport: Transport::Usb,
            kind: PairKind::Usb,
            adb_model: Some("TCL TAB A1 Plus".into()),
            expires_at: Instant::now() + Duration::from_secs(48),
        });
    }),
    ("pairing-usb-no-device", |s| {
        standby(s);
        s.tablet = Tablet::NoDevice;
        s.pair_request = Some(PairRequest {
            id: "8a41d0".into(),
            name: "TCL TAB A1 Plus".into(),
            code: String::new(),
            transport: Transport::Usb,
            kind: PairKind::Usb,
            adb_model: None,
            expires_at: Instant::now() + Duration::from_secs(48),
        });
    }),
    ("pair-qr", |s| {
        standby(s);
        s.tablet = Tablet::NoDevice;
        s.pair_qr = PairQrState::Ready(PairQr {
            uri: SAMPLE_QR_URI.into(),
            addresses: vec!["192.168.1.42".into()],
            port: 7878,
            expires_at: Instant::now() + Duration::from_secs(118),
            image: qr::QrImage::encode(SAMPLE_QR_URI).expect("the sample QR code encodes"),
        });
    }),
    ("pair-qr-expired", |s| {
        standby(s);
        s.tablet = Tablet::NoDevice;
        s.pair_qr = PairQrState::Expired { reason: "timed out".into() };
    }),
    ("pair-qr-error", |s| {
        standby(s);
        s.tablet = Tablet::NoDevice;
        s.pair_qr = PairQrState::Error(
            "No local network address found. Connect to Wi-Fi or Ethernet and try again.".into(),
        );
    }),
    ("paired-usb-toast", |s| {
        s.tablets = vec![tablet("8a41d0", "TCL TAB A1 Plus", Some("2026-12-05T18:20:00Z"))];
        s.set_presence("8a41d0", Presence::Active);
        s.pair_note = Some(("Paired with TCL TAB A1 Plus over USB".into(), Instant::now() + Duration::from_secs(5)));
    }),
    ("tablets-list", |s| {
        s.tablets = vec![
            tablet("8a41d0", "TCL TAB A1 Plus", Some("2026-12-05T18:20:00Z")),
            tablet("b7e210", "Pixel Tablet", Some("2026-11-28T09:12:00Z")),
        ];
        s.set_presence("8a41d0", Presence::Active);
        s.set_presence("b7e210", Presence::Standby);
    }),
    ("tablets-empty", |s| {
        s.tablets.clear();
    }),
    ("tablet-forget", |s| {
        s.tablets = vec![tablet("8a41d0", "TCL TAB A1 Plus", Some("2026-12-05T18:20:00Z"))];
        s.set_presence("8a41d0", Presence::Active);
        s.confirm_forget = Some("8a41d0".into());
    }),
    ("tablet-rename", |s| {
        s.tablets = vec![tablet("8a41d0", "TCL TAB A1 Plus", Some("2026-12-05T18:20:00Z"))];
        s.set_presence("8a41d0", Presence::Active);
        s.begin_rename();
    }),
    ("driver-missing", |s| {
        standby(s);
        s.tablet = Tablet::NoDevice;
        s.driver = Some(Driver {
            installed: false,
            url: Some("https://github.com/VirtualDrivers/Virtual-Display-Driver/releases".into()),
        });
    }),
    ("streaming", |_| {}),
    ("airdrop-wifi", |s| {
        if let Some(client) = s.client.as_mut() {
            client.transport = Transport::Wifi;
        }
        s.airdrop_everyone = true;
    }),
    ("install-signature-mismatch", |s| {
        standby(s);
        s.tablet = Tablet::Found { model: "TCL TAB A1 Plus".into(), installed: false, installing: false };
        s.last_error = Some(adb::SIGNATURE_MISMATCH_NOTE.into());
    }),
        ("login-item-enabled", |s| s.login_item = Some(LoginItemStatus::Enabled)),
    ("login-item-approval", |s| s.login_item = Some(LoginItemStatus::RequiresApproval)),
    ("login-item-hidden", |s| s.login_item = Some(LoginItemStatus::Unsupported)),
];

/// Whether this launch came from the login item, which starts the window minimized.
fn launched_at_login<I, S>(args: I) -> bool
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    args.into_iter().any(|arg| arg.as_ref() == "--login")
}

fn main() {
    rune::prewarm_gpu();
    rune::set_app_id("com.andresmarpz.sidetab");
    // The icon embedded by build.rs (app/windows/sidetab.rc), for the title bar and taskbar.
    #[cfg(target_os = "windows")]
    rune::set_app_icon_resource(1);
    let spec = AppSpec::<State> {
        min_size: Some((480.0, 600.0)),
        scenes: SCENES,
        setup: Some(build_setup),
        poll: Some(poll),
        ..AppSpec::new("Sidetab", (520.0, 720.0), State::new, build_view)
    };
    let mut app = App::new(spec)
        .window_options(rune::WindowOptions { max_size: Some((600.0, 960.0)), ..Default::default() })
        .titlebar(rune::Titlebar::new(HEADER))
        .on_quit(on_quit);
    #[cfg(target_os = "macos")]
    {
        app = app.font_smoothing(rune::FontSmoothing::Off);
    }
    let handle = app.handle();
    let tray_handle = handle.clone();
    let mut minimize = !rune::is_headless() && launched_at_login(std::env::args().skip(1));
    app = app.on_ready(move |_window| {
        tray::install(tray_handle.clone());
        if std::mem::take(&mut minimize)
            && let Some(handle) = HANDLE.get()
        {
            handle.minimize();
        }
    });
    let _ = HANDLE.set(handle);
    app.run();
}

#[cfg(test)]
mod render_tests {
    use super::*;
    use rune::{App, ElementInfo, Env, Runtime};

    /// A headless window tall enough to show every card, drawn once.
    fn window() -> Runtime<State> {
        let spec = AppSpec::<State>::new("Sidetab", (460.0, 900.0), State::new, crate::build_view);
        let mut rt = App::new(spec).headless_runtime((460.0, 900.0), Env::new(true, 1.0));
        rt.frame(0.0);
        rt
    }

    fn element(rt: &Runtime<State>, key: &str) -> Option<ElementInfo> {
        rt.elements().into_iter().find(|node| node.key.as_deref() == Some(key))
    }

    fn text_of(rt: &Runtime<State>, key: &str) -> String {
        element(rt, key).and_then(|node| node.text).unwrap_or_else(|| panic!("no text at {key}"))
    }

    fn labels(rt: &Runtime<State>) -> Vec<String> {
        rt.elements()
            .into_iter()
            .filter(|node| node.role == "button")
            .filter_map(|node| node.label)
            .collect()
    }

    #[test]
    fn the_code_card_shows_the_code_and_its_own_buttons() {
        let mut rt = window();
        rt.update(|state, _| {
            state.pair_request = Some(PairRequest {
                id: "8a41d0".into(),
                name: "TCL TAB A1 Plus".into(),
                code: "042 917".into(),
                transport: Transport::Wifi,
                kind: PairKind::Code,
                adb_model: None,
                expires_at: Instant::now() + Duration::from_secs(50),
            });
        });
        rt.frame(0.0);
        assert_eq!(text_of(&rt, "pairing-title"), "Pair with TCL TAB A1 Plus?");
        assert_eq!(
            text_of(&rt, "pairing-detail"),
            "TCL TAB A1 Plus on your Wi-Fi. Check the code matches the tablet."
        );
        assert_eq!(text_of(&rt, "pairing-code"), "042 917");
        let buttons = labels(&rt);
        assert!(buttons.contains(&"Don't pair".to_owned()), "{buttons:?}");
        assert!(buttons.contains(&"Pair".to_owned()), "{buttons:?}");
    }

    #[test]
    fn the_usb_card_names_the_adb_model_and_has_no_code() {
        let mut rt = window();
        rt.update(|state, _| {
            state.tablet =
                Tablet::Found { model: "TCL TAB A1 Plus".into(), installed: true, installing: false };
            state.pair_request = Some(PairRequest {
                id: "8a41d0".into(),
                name: "TCL TAB A1 Plus".into(),
                code: String::new(),
                transport: Transport::Usb,
                kind: PairKind::Usb,
                adb_model: Some("TCL TAB A1 Plus".into()),
                expires_at: Instant::now() + Duration::from_secs(50),
            });
        });
        rt.frame(0.0);
        assert_eq!(text_of(&rt, "pairing-detail"), "Connected over USB · TCL TAB A1 Plus");
        assert!(element(&rt, "pairing-code").is_none(), "a USB card never shows a code");
        let buttons = labels(&rt);
        assert!(buttons.contains(&"Not now".to_owned()), "{buttons:?}");
        assert!(buttons.contains(&"Pair".to_owned()), "{buttons:?}");
    }

    #[test]
    fn the_usb_card_warns_when_no_tablet_is_attached() {
        let mut rt = window();
        rt.update(|state, _| {
            state.tablet = Tablet::NoDevice;
            state.pair_request = Some(PairRequest {
                id: "8a41d0".into(),
                name: "TCL TAB A1 Plus".into(),
                code: String::new(),
                transport: Transport::Usb,
                kind: PairKind::Usb,
                adb_model: None,
                expires_at: Instant::now() + Duration::from_secs(50),
            });
        });
        rt.frame(0.0);
        assert_eq!(
            text_of(&rt, "pairing-detail"),
            "Connected over USB. No tablet is attached through adb — only pair if you just plugged one in."
        );
        assert!(element(&rt, "pairing-code").is_none());
    }

    fn ready_qr(state: &mut State) {
        state.pair_qr = PairQrState::Ready(PairQr {
            uri: SAMPLE_QR_URI.into(),
            addresses: vec!["192.168.1.42".into()],
            port: 7878,
            expires_at: Instant::now() + Duration::from_secs(118),
            image: qr::QrImage::encode(SAMPLE_QR_URI).expect("the sample QR code encodes"),
        });
    }

    #[test]
    fn the_qr_sheet_shows_the_code_and_a_countdown() {
        let mut rt = window();
        rt.update(|state, _| ready_qr(state));
        rt.frame(0.0);
        assert!(element(&rt, "pair-qr-card").is_some(), "the sheet shows");
        assert!(element(&rt, "pair-qr-code").is_some(), "the QR widget shows");
        let countdown = text_of(&rt, "pair-qr-countdown");
        assert!(countdown.starts_with("Expires in "), "{countdown}");
        assert!(element(&rt, "pair-qr-button").is_some(), "the button stays in the tablets card");
        assert!(labels(&rt).contains(&"Close".to_owned()));
    }

    #[test]
    fn the_expired_qr_sheet_offers_a_new_code() {
        let mut rt = window();
        rt.update(|state, _| state.pair_qr = PairQrState::Expired { reason: "timed out".into() });
        rt.frame(0.0);
        assert!(element(&rt, "pair-qr-code").is_none(), "an expired code is gone");
        assert_eq!(text_of(&rt, "pair-qr-status"), "This code expired.");
        assert!(labels(&rt).contains(&"New code".to_owned()));
    }

    #[test]
    fn the_qr_sheet_repeats_the_engine_error_and_offers_close() {
        let mut rt = window();
        rt.update(|state, _| {
            state.pair_qr = PairQrState::Error(
                "No local network address found. Connect to Wi-Fi or Ethernet and try again.".into(),
            );
        });
        rt.frame(0.0);
        assert!(element(&rt, "pair-qr-code").is_none());
        assert_eq!(
            text_of(&rt, "pair-qr-status"),
            "No local network address found. Connect to Wi-Fi or Ethernet and try again."
        );
        assert!(labels(&rt).contains(&"Close".to_owned()));
    }
}

#[cfg(test)]
mod tests {
    use super::launched_at_login;

    #[test]
    fn a_login_launch_is_recognised_among_other_arguments() {
        assert!(launched_at_login(["--login"]), "the flag alone");
        assert!(!launched_at_login(["--snap", "out.png"]), "a plain snapshot run");
        assert!(launched_at_login(["--snap", "out.png", "--login"]), "the flag among others");
        assert!(!launched_at_login(["--login=1"]), "no invented assignment form");
        assert!(!launched_at_login(["login"]), "no missing dashes");
    }
}
