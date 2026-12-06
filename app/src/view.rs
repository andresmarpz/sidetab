//! The window: one scrolling column of status, settings and permissions.

mod chrome;
mod layout;
mod pairing;
mod settings;
mod status;
mod tablets;

pub use chrome::HEADER;

use rune::{Cx, El, ScrollSpec, col};
use rune_kit::Kit;

use crate::state::State;
use layout::{PAGE_GUTTER, PAGE_MAX_WIDTH, SCROLL_FADE};

pub fn view(s: &State, cx: &mut Cx<State>) -> El {
    let k = Kit::neutral(cx.system_dark());
    let mut layer = Vec::new();
    pairing::qr_pair_sheet(s, &k, &mut layer);

    let window = col()
        .key("window")
        .w_full()
        .h_full()
        .fill(k.c.bg_deep)
        .child(chrome::titlebar(&k, cx.chrome_insets()))
        .child(
            col()
                .key("viewport")
                .w_full()
                .grow(1.0)
                .min_h(0.0)
                .min_w(0.0)
                .items_center()
                .scroll(ScrollSpec { stick_bottom: false })
                .scroll_edge_fade(SCROLL_FADE)
                .child(
                    col()
                        .key("content")
                        .w_full()
                        .max_w(PAGE_MAX_WIDTH)
                        .px(PAGE_GUTTER)
                        .pt(16.0)
                        .pb(24.0)
                        .gap(16.0)
                        .instant_changes()
                        .children(sections(s, &k)),
                ),
        );

    rune_kit::root(window, layer)
}

fn sections(s: &State, k: &Kit) -> Vec<El> {
    let mut out = Vec::new();
    if let Some(request) = &s.pair_request {
        out.push(pairing::pairing_card(request, k));
    }
    out.push(status::status_card(s, k));
    #[cfg(target_os = "macos")]
    out.extend(status::permissions_section(s, k));
    out.extend(status::driver_section(s, k));
    out.push(tablets::tablets_section(s, k));
    out.push(settings::display_section(s, k));
    out.push(settings::streaming_section(s, k));
    out.extend(settings::general_section(s, k));
    out.push(settings::about_section(s, k));
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::settings::Settings;
    use crate::state::{Display, Permissions, Stats};
    use crate::state::{Client, PairKind, PairedTablet, PairRequest, Presence, Tablet, Transport};
    use rune::{App, AppSpec, Env, LoginItemStatus, Runtime};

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
                state.engine = crate::state::EngineState::Ready;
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
    fn an_error_still_shows_under_a_higher_priority_notice() {
        let mut rt = connected((560.0, 1300.0));
        rt.update(|state, _| {
            state.client = None;
            state.tablet = Tablet::Found { model: "TCL TAB A1 Plus".into(), installed: false, installing: false };
            state.apk = Some(std::path::PathBuf::from("dist/sidetab.apk"));
            state.last_error = Some("Could not install the tablet app".into());
        });
        rt.frame(0.0);
        assert!(rt.find("notice-install").is_some(), "the install notice wins the top band");
        assert!(rt.find("last-error").is_some(), "the install failure is not hidden behind it");
        rt.update(|state, _| {
            state.engine = crate::state::EngineState::Failed("Engine stopped (exit 1)".into());
            state.last_error = Some("Engine stopped (exit 1)".into());
        });
        rt.frame(0.0);
        assert!(rt.find("last-error").is_none(), "the same reason is not shown twice");
        rt.update(|state, _| state.client = Some(client(2400, 1600)));
        rt.frame(0.0);
        assert!(rt.find("disconnect-button").is_some(), "a lingering client can still be dropped");
        assert!(rt.find("status-stats").is_none(), "but the engine failure outranks its stats");
    }

    #[test]
    fn the_column_stays_centred_and_streaming_is_always_on_the_page() {
        for width in [380.0, 460.0, 1000.0] {
            let mut rt = connected((width, 700.0));
            let (column, _) = rt.find("content").expect("the content column");
            assert!((column - width / 2.0).abs() < 1.0, "column centred at {width}: {column}");
            let (card, _) = rt.find("display-card").expect("the Display card");
            assert!((card - width / 2.0).abs() < 1.0, "card centred at {width}: {card}");
            let (tablets, _) = rt.find("tablets-card").expect("the Tablets card");
            assert!((tablets - width / 2.0).abs() < 1.0, "tablets card centred at {width}: {tablets}");
            assert!(rt.find("advanced-body").is_none(), "the old disclosure is gone");
            assert!(rt.find("streaming-card").is_some(), "streaming settings are a first-class section");
            assert!(rt.find("dynamic-resolution-row-switch").is_some(), "the motion toggle sits in Streaming");
            assert!(rt.find("regions-row-switch").is_some(), "the exact UI updates toggle sits in Streaming");
            assert!(rt.find("front-buffer-row-switch").is_some(), "the low-latency present toggle sits in Streaming");
            assert!(rt.find("high-refresh-row-switch").is_some(), "the 120 Hz toggle sits in Streaming");
            rt.update(|state, _| state.settings.advanced = true);
            rt.frame(0.0);
            assert!(rt.find("streaming-card").is_some(), "a remembered disclosure changes nothing");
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
    fn a_signature_mismatch_install_failure_shows_under_the_install_notice() {
        let mut rt = connected((560.0, 1300.0));
        let note = crate::adb::SIGNATURE_MISMATCH_NOTE;
        rt.update(|state, _| {
            state.client = None;
            state.tablet = Tablet::Found { model: "TCL TAB A1 Plus".into(), installed: false, installing: false };
            state.apk = Some(std::path::PathBuf::from("dist/sidetab.apk"));
            state.last_error = Some(note.into());
        });
        rt.frame(0.0);
        let shown = rt.elements().into_iter().any(|node| node.text.as_deref() == Some(note));
        assert!(shown, "the uninstall advice is on screen");
    }

    #[test]
    fn the_airdrop_hint_shows_only_for_a_wifi_tablet() {
        let mut rt = connected((560.0, 1300.0));
        rt.update(|state, _| state.airdrop_everyone = true);
        rt.frame(0.0);
        assert!(rt.find("airdrop-hint").is_none(), "USB is unaffected by AirDrop");
        rt.update(|state, _| {
            if let Some(client) = state.client.as_mut() {
                client.transport = Transport::Wifi;
            }
        });
        rt.frame(0.0);
        assert!(rt.find("airdrop-hint").is_some(), "a Wi-Fi tablet gets the hint");
        rt.update(|state, _| state.airdrop_everyone = false);
        rt.frame(0.0);
        assert!(rt.find("airdrop-hint").is_none(), "Contacts Only clears it");
    }

    #[test]
    fn the_qr_sheet_mounts_only_while_it_is_open() {
        let mut rt = connected((560.0, 680.0));
        assert!(rt.find("qr-pair-dialog").is_none(), "the sheet starts closed");
        assert!(rt.find("qr-pair-slot").is_none());

        rt.update(|state, _| state.request_pair_qr());
        rt.frame(0.0);
        assert!(rt.find("qr-pair-dialog").is_some(), "Show QR code opens the sheet");
        assert!(rt.find("qr-pair-slot").is_some(), "the sheet reserves the QR slot");

        rt.update(|state, _| {
            state.pair_request = Some(PairRequest {
                id: "8a41d0".into(),
                name: "TCL TAB A1 Plus".into(),
                code: String::new(),
                transport: Transport::Usb,
                kind: PairKind::Usb,
                adb_model: Some("TCL TAB A1 Plus".into()),
                expires_at: std::time::Instant::now() + std::time::Duration::from_secs(50),
            });
        });
        rt.frame(0.0);
        assert!(rt.find("qr-pair-dialog").is_none(), "a pairing card is never hidden behind the sheet");
        assert!(rt.find("pair-accept").is_some(), "and it can be answered");
        rt.update(|state, _| state.pair_request = None);
        rt.frame(0.0);
        assert!(rt.find("qr-pair-dialog").is_some(), "the sheet returns after the answer");

        rt.update(|state, _| state.close_pair_qr());
        rt.frame(0.0);
        assert!(rt.find("qr-pair-dialog").is_none(), "closing the sheet unmounts it");
    }

    #[test]
    fn the_general_section_shows_only_where_the_login_item_is_known() {
        let mut rt = connected((560.0, 680.0));
        for hidden in [None, Some(LoginItemStatus::NotFound), Some(LoginItemStatus::Unsupported)] {
            rt.update(|state, _| state.login_item = hidden);
            rt.frame(0.0);
            assert!(rt.find("general-section").is_none(), "no General section for {hidden:?}");
            assert!(rt.find("login-item-row").is_none(), "no login row for {hidden:?}");
        }
        for shown in [
            LoginItemStatus::Enabled,
            LoginItemStatus::Disabled,
            LoginItemStatus::RequiresApproval,
        ] {
            rt.update(|state, _| state.login_item = Some(shown));
            rt.frame(0.0);
            assert!(rt.find("general-section").is_some(), "a General section for {shown:?}");
            assert!(rt.find("login-item-row").is_some(), "an Open at login row for {shown:?}");
            assert!(rt.find("login-item-switch").is_some(), "a switch for {shown:?}");
        }
    }

    #[test]
    fn the_login_item_approval_link_appears_only_while_approval_is_pending() {
        let mut rt = connected((560.0, 680.0));
        rt.update(|state, _| state.login_item = Some(LoginItemStatus::RequiresApproval));
        rt.frame(0.0);
        assert!(rt.find("login-item-approval-link").is_some(), "pending approval offers the settings link");

        for settled in [LoginItemStatus::Enabled, LoginItemStatus::Disabled] {
            rt.update(|state, _| state.login_item = Some(settled));
            rt.frame(0.0);
            assert!(rt.find("login-item-approval-link").is_none(), "no link for {settled:?}");
        }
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
        assert!(rt.find("pair-qr-row").is_some(), "the QR pairing row always sits at the bottom");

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
        assert!(rt.find("driver-notice").is_some(), "a missing driver has a card");
        rt.update(|state, _| state.driver = Some(crate::state::Driver { installed: true, url: None }));
        rt.frame(0.0);
        assert!(rt.find("driver-notice").is_none(), "an installed driver says nothing");
    }

    #[test]
    fn the_size_caption_divides_the_screen_by_the_scale() {
        let mut state = State::new();
        state.settings = Settings::default();
        assert_eq!(settings::display_caption(&state), None, "no tablet, no caption");
        state.client = Some(client(2400, 1600));
        assert_eq!(settings::display_caption(&state).as_deref(), Some("Looks like 1200 × 800"));
        state.settings.scale = 1.0;
        assert_eq!(settings::display_caption(&state).as_deref(), Some("Looks like 2400 × 1600"));
        state.client = Some(client(0, 0));
        assert_eq!(settings::display_caption(&state), None, "an unreported size says nothing");
    }
}
