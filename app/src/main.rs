//! Sidetab's desktop app: it supervises the display engine and the USB tablet, and shows status
//! and display settings. `cargo run -- --snap out.png` renders the connected look headlessly.

#![forbid(unsafe_code)]

mod adb;
mod engine;
mod mail;
mod paths;
mod settings;
mod state;
mod view;

use rune::{App, AppSpec, Cx, El, Tx, Waker};

use view::HEADER;

use state::{EngineState, Permissions, State, Tablet, Transport};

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
];

fn main() {
    rune::prewarm_gpu();
    rune::set_app_id("com.andresmarpz.sidetab");
    let spec = AppSpec::<State> {
        min_size: Some((380.0, 420.0)),
        scenes: SCENES,
        setup: Some(build_setup),
        poll: Some(poll),
        ..AppSpec::new("Sidetab", (460.0, 412.0), State::new, build_view)
    };
    App::new(spec).titlebar(rune::Titlebar::new(HEADER)).on_quit(on_quit).run();
}
