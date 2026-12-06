//! Sidetab's desktop app: it supervises the display engine and the USB tablet, and shows status
//! and display settings. `cargo run -- --snap out.png` renders the connected look headlessly.

#![forbid(unsafe_code)]
// A release build is a GUI app on Windows: no console window opens beside it from the Start
// menu. Debug builds keep the console for logs.
#![cfg_attr(all(target_os = "windows", not(debug_assertions)), windows_subsystem = "windows")]

mod adb;
mod engine;
mod mail;
mod paths;
mod settings;
mod state;
mod view;

use std::time::{Duration, Instant};

use rune::{App, AppSpec, Cx, El, Tx, Waker};

use view::HEADER;

use state::{
    Driver, EngineState, PairedTablet, PairRequest, Permissions, Presence, State, Tablet, Transport,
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
}

fn tablet(id: &str, name: &str, last_seen: Option<&str>) -> PairedTablet {
    PairedTablet { id: id.into(), name: name.into(), last_seen: last_seen.map(str::to_owned) }
}

const SCENES: &[(&str, fn(&mut State))] = &[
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
            auto: false,
            expires_at: Instant::now() + Duration::from_secs(48),
        });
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
];

fn main() {
    rune::prewarm_gpu();
    rune::set_app_id("com.andresmarpz.sidetab");
    // The icon embedded by build.rs (app/windows/sidetab.rc), for the title bar and taskbar.
    #[cfg(target_os = "windows")]
    rune::set_app_icon_resource(1);
    let spec = AppSpec::<State> {
        min_size: Some((380.0, 420.0)),
        scenes: SCENES,
        setup: Some(build_setup),
        poll: Some(poll),
        ..AppSpec::new("Sidetab", (460.0, 412.0), State::new, build_view)
    };
    let app = App::new(spec).titlebar(rune::Titlebar::new(HEADER)).on_quit(on_quit);
    let _ = HANDLE.set(app.handle());
    app.run();
}
