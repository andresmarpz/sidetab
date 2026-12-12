//! Menu bar / notification-area icon and its popover.
//!
//! The icon is a template image with three states: an outline tablet (idle), a filled tablet
//! (streaming) and a tablet with a badge (a pairing request or a stopped engine). Clicking it
//! opens a borderless launcher panel under the icon; a right click opens the same actions as a
//! native menu. Where `Tray::rect()` has no answer (Linux), the native menu is the only entry.

use std::sync::atomic::{AtomicBool, AtomicU8, Ordering};
use std::sync::{Mutex, MutexGuard, OnceLock};
use std::time::{Duration, Instant};

use rune::{
    AppHandle, Cx, El, Key, KeyEvent, Tray, TrayEvent, TrayIcon, TrayItem, TraySpec, Tx, col, el,
    row, text,
};
use rune_kit::{Kit, SegmentedControl};

use crate::nav::Page;
use crate::state::{EngineState, State, Transport};

/// The popover's width in points.
pub const POPOVER_WIDTH: f32 = 340.0;
/// The height the popover is placed by, before its content settles.
const POPOVER_HEIGHT: f32 = 337.0;
const POPOVER_RADIUS: f32 = 14.0;
/// How long after a blur a tray click still counts as the one that closed it.
const REOPEN_GUARD: Duration = Duration::from_millis(250);
/// If no frame is presented after opening, the entrance settles by this deadline.
const ENTRANCE_DEADLINE: Duration = Duration::from_millis(200);

static APP: OnceLock<AppHandle<State>> = OnceLock::new();
static TRAY: Mutex<Option<Tray>> = Mutex::new(None);
static POPOVER: OnceLock<rune::WindowHandle> = OnceLock::new();
/// "Show in menu bar": on unless the Settings page turns it off.
static VISIBLE: AtomicBool = AtomicBool::new(true);
static SHOWN: AtomicBool = AtomicBool::new(false);
static SETTLED: AtomicBool = AtomicBool::new(true);
static OPENED_AT: Mutex<Option<Instant>> = Mutex::new(None);
static CLOSED_AT: Mutex<Option<Instant>> = Mutex::new(None);
static LAST_ICON: AtomicU8 = AtomicU8::new(u8::MAX);
static LAST_MENU: AtomicU8 = AtomicU8::new(u8::MAX);

fn lock<T>(slot: &'static Mutex<T>) -> MutexGuard<'static, T> {
    slot.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
}

/// Starts the menu bar icon and builds the hidden popover. Runs on the UI thread once the main
/// window is ready; on macOS `Tray::new` must be called there.
pub fn install(app: AppHandle<State>) {
    if rune::is_headless() || APP.set(app.clone()).is_err() {
        return;
    }
    if VISIBLE.load(Ordering::Relaxed) {
        create_tray();
    }
    create_popover(&app);
}

/// Shows or hides the menu bar icon ("Show in menu bar" in Settings).
#[allow(dead_code)] // Called by the Settings page.
pub fn set_visible(visible: bool) {
    VISIBLE.store(visible, Ordering::Relaxed);
    if rune::is_headless() || APP.get().is_none() {
        return;
    }
    if visible {
        create_tray();
    } else {
        close_popover();
        *lock(&TRAY) = None;
        LAST_ICON.store(u8::MAX, Ordering::Relaxed);
        LAST_MENU.store(u8::MAX, Ordering::Relaxed);
    }
}

#[allow(dead_code)] // Read by the Settings page.
pub fn visible() -> bool {
    VISIBLE.load(Ordering::Relaxed)
}

/// Matches the icon and menu to the state; cheap enough to run from every poll.
pub fn sync(s: &State) {
    if rune::is_headless() {
        return;
    }
    let slot = lock(&TRAY);
    let Some(tray) = slot.as_ref() else { return };
    let icon = IconState::from_state(s);
    if LAST_ICON.swap(icon.code(), Ordering::Relaxed) != icon.code() {
        let _ = tray.set_icon(tray_icon(icon));
        tray.set_accessibility_label(icon.accessibility());
        tray.set_tooltip(icon.accessibility());
    }
    let menu = if s.client.is_some() { 1 } else { 0 };
    if LAST_MENU.swap(menu, Ordering::Relaxed) != menu {
        tray.set_menu(actions(s.client.is_some()));
    }
}

fn create_tray() {
    let mut slot = lock(&TRAY);
    if slot.is_some() {
        return;
    }
    let spec = TraySpec::new("com.andresmarpz.sidetab", "Sidetab", tray_icon(IconState::Idle))
        .tooltip(IconState::Idle.accessibility())
        .menu(actions(false))
        // Linux needs no icon rectangle, so its primary click opens the menu instead.
        .menu_on_primary_click(cfg!(target_os = "linux"));
    match Tray::new(spec, on_event) {
        Ok(tray) => {
            tray.set_accessibility_label(IconState::Idle.accessibility());
            LAST_ICON.store(IconState::Idle.code(), Ordering::Relaxed);
            LAST_MENU.store(0, Ordering::Relaxed);
            *slot = Some(tray);
        }
        Err(error) => eprintln!("Sidetab: no menu bar icon: {error}"),
    }
}

fn create_popover(app: &AppHandle<State>) {
    let spec = rune::SharedWindowSpec::new("popover", "Sidetab", (POPOVER_WIDTH, 120.0), popover_view)
        .configured_options(
            rune::WindowOptions::launcher_panel()
                .macos(|native| native.corner_radius(POPOVER_RADIUS).shadow(true)),
        )
        .fit_content_height()
        .keep_running()
        .on_focus(popover_focus)
        .on_key(popover_key)
        .on_visibility(popover_visibility)
        .poll(popover_poll)
        .on_frame_presented(|_| {
            if settle()
                && let Some(app) = APP.get()
            {
                app.update(|_, _| {});
            }
        })
        .on_created(|handle| {
            let _ = POPOVER.set(handle);
        });
    let handle = app.open_shared_window(spec);
    let _ = POPOVER.set(handle);
}

fn on_event(event: TrayEvent) {
    match event {
        TrayEvent::Activate { .. } => activate(),
        TrayEvent::Menu(id) => menu_action(&id),
        _ => {}
    }
}

fn activate() {
    let Some(app) = APP.get() else { return };
    app.update(|_, _| toggle());
}

/// Runs on the UI thread: the tray rectangle and the display list are read here.
fn toggle() {
    if SHOWN.load(Ordering::Relaxed) {
        close_popover();
        return;
    }
    if lock(&CLOSED_AT).is_some_and(|at| at.elapsed() < REOPEN_GUARD) {
        return;
    }
    let Some(popover) = POPOVER.get().cloned() else {
        focus_main();
        return;
    };
    let Some(rect) = tray_rect() else {
        focus_main();
        return;
    };
    position_popover(&popover, rect);
    SHOWN.store(true, Ordering::Relaxed);
    SETTLED.store(false, Ordering::Relaxed);
    *lock(&OPENED_AT) = Some(Instant::now());
    highlight(true);
    popover.open();
}

fn tray_rect() -> Option<[i32; 4]> {
    let slot = lock(&TRAY);
    slot.as_ref()?.rect()
}

fn position_popover(popover: &rune::WindowHandle, rect: [i32; 4]) {
    let displays = rune::displays();
    let cx = rect[0] + rect[2] / 2;
    let cy = rect[1] + rect[3] / 2;
    let display = displays
        .iter()
        .find(|d| {
            let (x, y) = d.position;
            let (w, h) = (d.size.0 as i32, d.size.1 as i32);
            cx >= x && cx < x + w && cy >= y && cy < y + h
        })
        .or_else(|| displays.iter().find(|d| d.primary));
    let scale = display.map_or(1.0, |d| d.scale as f32);
    let ((wx, wy), (ww, wh)) = display.map_or(
        ((0, 0), (u32::MAX / 2, u32::MAX / 2)),
        |d| d.work_area(),
    );
    popover.set_position(popover_origin(rect, scale, ((wx, wy), (ww, wh))));
}

/// Where the panel's top-left goes, in physical desktop pixels: centred under the icon, or
/// above it when the icon sits along the bottom edge (a Windows notification area).
fn popover_origin(rect: [i32; 4], scale: f32, work_area: ((i32, i32), (u32, u32))) -> (i32, i32) {
    let ((wx, wy), (ww, wh)) = work_area;
    let width = (POPOVER_WIDTH * scale).round() as i32;
    let height = (POPOVER_HEIGHT * scale).round() as i32;
    let gap = (6.0 * scale).round() as i32;
    let cx = rect[0] + rect[2] / 2;
    let mut x = cx - width / 2;
    if x + width > wx + ww as i32 {
        x = wx + ww as i32 - width;
    }
    if x < wx {
        x = wx;
    }
    let below = rect[1] + rect[3] + gap;
    let y = if below + height <= wy + wh as i32 {
        below
    } else {
        (rect[1] - gap - height).max(wy)
    };
    (x, y)
}

fn highlight(on: bool) {
    if let Some(tray) = lock(&TRAY).as_ref() {
        tray.set_highlighted(on);
    }
}

fn mark_closed() {
    SHOWN.store(false, Ordering::Relaxed);
    SETTLED.store(true, Ordering::Relaxed);
    *lock(&CLOSED_AT) = Some(Instant::now());
    highlight(false);
}

fn close_popover() {
    mark_closed();
    if let Some(popover) = POPOVER.get() {
        popover.close();
    }
}

/// Sets the entrance to its resting state once the panel has painted its opening frame.
fn settle() -> bool {
    if SHOWN.load(Ordering::Relaxed) && !SETTLED.load(Ordering::Relaxed) {
        SETTLED.store(true, Ordering::Relaxed);
        return true;
    }
    false
}

fn popover_focus(_: &mut State, focused: bool, tx: &mut Tx) {
    if !focused && SHOWN.load(Ordering::Relaxed) {
        mark_closed();
        tx.close_window();
    }
}

fn popover_visibility(_: &mut State, visible: bool, _: &mut Tx) {
    if !visible {
        mark_closed();
    }
}

fn popover_key(_: &mut State, key: &KeyEvent, tx: &mut Tx) -> bool {
    if key.key == Key::Escape && SHOWN.load(Ordering::Relaxed) {
        mark_closed();
        tx.close_window();
        return true;
    }
    false
}

fn popover_poll(_: &mut State, _: f64, tx: &mut Tx) -> bool {
    if !SHOWN.load(Ordering::Relaxed) || SETTLED.load(Ordering::Relaxed) {
        return false;
    }
    if lock(&OPENED_AT).is_some_and(|at| at.elapsed() >= ENTRANCE_DEADLINE) {
        SETTLED.store(true, Ordering::Relaxed);
        return true;
    }
    tx.wake_after(Duration::from_millis(60));
    false
}

fn focus_main() {
    if let Some(app) = APP.get() {
        app.focus();
    }
}

fn menu_action(id: &str) {
    let Some(app) = APP.get() else { return };
    match id {
        "disconnect" => app.update(|s, _| s.disconnect()),
        "pair" => app.update(|s, _| {
            s.request_pair_qr();
            focus_main();
        }),
        "open" => app.update(|_, _| focus_main()),
        "settings" => app.update(|s, _| {
            s.page = Page::Settings;
            focus_main();
        }),
        "quit" => app.update(|_, tx| tx.quit()),
        _ => {}
    }
}

fn actions(can_disconnect: bool) -> Vec<TrayItem> {
    vec![
        TrayItem::action("disconnect", "Disconnect").enabled(can_disconnect),
        TrayItem::action("pair", "Pair tablet…"),
        TrayItem::Separator,
        TrayItem::action("open", "Open Sidetab"),
        TrayItem::action("settings", "Settings…"),
        TrayItem::action("quit", "Quit Sidetab"),
    ]
}

/// The popover, drawn in its own borderless panel.
pub fn popover_view(s: &State, cx: &mut Cx<State>) -> El {
    let k = Kit::neutral(cx.system_dark());
    let mut surface = col()
        .key("tray-popover")
        .w_full()
        .fill(k.c.layer_01)
        .radius(POPOVER_RADIUS)
        .border(1.0, k.c.border_base)
        .clip_rounded(POPOVER_RADIUS)
        .child(hero(s, &k))
        .child(divider(&k))
        .child(frame_rate_row(s, &k))
        .child(divider(&k))
        .child(menu(&k, s));
    if SHOWN.load(Ordering::Relaxed) && !SETTLED.load(Ordering::Relaxed) {
        surface = surface.opacity(0.0).offset(0.0, -4.0);
    }
    let surface = surface
        .opacity_motion(rune::Curve::tween(0.14, rune::Easing::ENTER))
        .offset_motion(rune::Curve::tween(0.14, rune::Easing::ENTER));
    col().key("tray-window").w_full().padding(6.0).child(surface)
}

fn hero(s: &State, k: &Kit) -> El {
    let mut copy = col()
        .grow(1.0)
        .min_w(0.0)
        .gap(3.0)
        .child(
            text(state_label(s))
                .key("tray-state-label")
                .font(k.ty.body)
                .color(k.c.text_muted),
        )
        .child(
            text(hero_name(s))
                .key("tray-name")
                .font(k.ty.body_medium)
                .color(k.c.text_base),
        );
    if let Some(meta) = meta(s) {
        copy = copy.child(
            text(meta)
                .key("tray-meta")
                .font(k.ty.caption())
                .color(k.c.text_muted),
        );
    }
    row()
        .key("tray-hero")
        .w_full()
        .pt(14.0)
        .pb(12.0)
        .px(16.0)
        .gap(12.0)
        .center_y()
        .child(tablet_art(s, k))
        .child(copy)
}

/// `device_art` is private inside `view`, so the popover draws its own tablet stand-in.
fn tablet_art(s: &State, k: &Kit) -> El {
    let lit = s.client.is_some();
    let screen = el()
        .w_full()
        .h_full()
        .radius(3.0)
        .fill(if lit { k.c.bg_accent } else { k.c.layer_03 });
    el()
        .key("tray-hero-art")
        .size(58.0, 40.0)
        .radius(6.0)
        .fill(k.c.bg_deep)
        .border(1.0, k.c.border_base)
        .center()
        .a11y_hidden()
        .child(el().size(48.0, 30.0).radius(4.0).fill(k.c.bg_deep).center().child(screen))
}

fn divider(k: &Kit) -> El {
    el().w_full().h(1.0).fill(k.c.border_muted).a11y_hidden()
}

fn frame_rate_row(s: &State, k: &Kit) -> El {
    let control = SegmentedControl::new(&["30", "60", "120"], Some(s.settings.fps_index()))
        .segment_size(52.0, 30.0)
        .label("Frame rate")
        .on_pick(|s: &mut State, index, _| s.set_fps(index))
        .build(k)
        .key("tray-fps");
    row()
        .key("tray-fps-row")
        .w_full()
        .h(52.0)
        .px(16.0)
        .center_y()
        .justify_between()
        .child(
            text("Frame rate")
                .font(k.ty.body_medium)
                .color(k.c.text_base),
        )
        .child(control)
}

fn menu(k: &Kit, s: &State) -> El {
    col()
        .key("tray-menu")
        .w_full()
        .pt(4.0)
        .pb(6.0)
        .child(menu_item(k, "tray-disconnect", "Disconnect", s.client.is_some(), |s, _| {
            s.disconnect();
        }))
        .child(menu_item(k, "tray-pair", "Pair tablet…", true, |s, tx| {
            s.request_pair_qr();
            focus_main();
            tx.close_window();
        }))
        .child(el().w_full().px(16.0).py(5.0).child(divider(k)))
        .child(menu_item(k, "tray-open", "Open Sidetab", true, |_, tx| {
            focus_main();
            tx.close_window();
        }))
        .child(menu_item(k, "tray-settings", "Settings…", true, |s, tx| {
            s.page = Page::Settings;
            focus_main();
            tx.close_window();
        }))
        .child(menu_item(k, "tray-quit", "Quit Sidetab", true, |_, tx| tx.quit()))
}

fn menu_item(
    k: &Kit,
    key: &str,
    label: &str,
    enabled: bool,
    action: impl Fn(&mut State, &mut Tx) + 'static,
) -> El {
    let item = row()
        .key(key)
        .role("button")
        .label(label.to_owned())
        .focusable(enabled)
        .disabled(!enabled)
        .w_full()
        .h(32.0)
        .px(16.0)
        .center_y()
        .child(text(label.to_owned()).font(k.ty.body).color(k.c.text_base));
    if enabled {
        k.interactive(item).on_press_tx(move |s: &mut State, tx: &mut Tx| action(s, tx))
    } else {
        item.opacity(0.4)
    }
}

fn state_label(s: &State) -> String {
    if let Some(client) = &s.client {
        return match client.transport {
            Transport::Usb => "Streaming over USB-C".into(),
            Transport::Wifi => "Streaming over Wi-Fi".into(),
        };
    }
    match s.engine {
        EngineState::Failed(_) | EngineState::Missing => "Couldn't start".into(),
        EngineState::Starting | EngineState::Cooling { .. } => "Connecting…".into(),
        EngineState::Ready => "Not connected".into(),
    }
}

fn hero_name(s: &State) -> String {
    s.client
        .as_ref()
        .map_or_else(|| "No tablet".into(), |client| client.device.clone())
}

fn meta(s: &State) -> Option<String> {
    let client = s.client.as_ref()?;
    let fps = s.stats.map_or(client.fps as f32, |stats| stats.fps);
    let mut parts = vec![
        format!("{} × {}", client.stream_width_px, client.stream_height_px),
        format!("{fps:.0} fps"),
    ];
    if let Some(stats) = s.stats {
        parts.push(format!("{:.1} ms", stats.rtt_ms));
    }
    Some(parts.join(" · "))
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum IconState {
    Idle,
    Streaming,
    Attention,
}

impl IconState {
    fn from_state(s: &State) -> IconState {
        if s.pair_request.is_some()
            || matches!(s.engine, EngineState::Failed(_) | EngineState::Missing)
        {
            IconState::Attention
        } else if s.client.is_some() {
            IconState::Streaming
        } else {
            IconState::Idle
        }
    }

    fn code(self) -> u8 {
        match self {
            IconState::Idle => 0,
            IconState::Streaming => 1,
            IconState::Attention => 2,
        }
    }

    fn accessibility(self) -> &'static str {
        match self {
            IconState::Idle => "Sidetab: idle",
            IconState::Streaming => "Sidetab: streaming",
            IconState::Attention => "Sidetab: needs attention",
        }
    }
}

/// A 22 pt template image, with a 2× bitmap for HiDPI menu bars.
fn tray_icon(state: IconState) -> TrayIcon {
    TrayIcon::rgba(22, 22, icon_rgba(state, 22))
        .with_rgba(44, 44, icon_rgba(state, 44))
        .point_size(22.0, 22.0)
        .template(true)
}

const SAMPLES: u32 = 4;

/// Straight RGBA pixels: the alpha mask is the glyph, the colour is its fallback tint.
fn icon_rgba(state: IconState, size: u32) -> Vec<u8> {
    let scale = size as f32 / 22.0;
    let mut pixels = vec![0u8; (size * size * 4) as usize];
    for y in 0..size {
        for x in 0..size {
            let mut inside = 0u32;
            for sy in 0..SAMPLES {
                for sx in 0..SAMPLES {
                    let px = (x as f32 + (sx as f32 + 0.5) / SAMPLES as f32) / scale;
                    let py = (y as f32 + (sy as f32 + 0.5) / SAMPLES as f32) / scale;
                    if ink(state, px, py) {
                        inside += 1;
                    }
                }
            }
            let alpha = (inside * 255 / (SAMPLES * SAMPLES)) as u8;
            let index = ((y * size + x) * 4) as usize;
            pixels[index..index + 3].fill(0);
            pixels[index + 3] = alpha;
        }
    }
    pixels
}

fn ink(state: IconState, x: f32, y: f32) -> bool {
    if state == IconState::Attention && circle(x, y, 17.0, 5.6, 3.3) <= 0.0 {
        return circle(x, y, 17.0, 5.6, 2.3) <= 0.0;
    }
    // Mirror the upper display through the centre to form the lower half of the S.
    let scale = if state == IconState::Streaming { 0.32 } else { 0.27 };
    let x = (x - 11.0) / scale + 32.0;
    let y = (y - 11.0) / scale + 32.0;
    display(x, y) || display(64.0 - x, 64.0 - y)
}

fn display(x: f32, y: f32) -> bool {
    if !(10.0..41.0).contains(&y) || x < 4.0 {
        return false;
    }
    if x < 12.0 && circle(x, y, 12.0, y.clamp(18.0, 33.0), 8.0) > 0.0 {
        return false;
    }
    // Follow the two quadratic curves on the inside edge of brand/app-icon.svg.
    let edge = if y < 18.0 {
        42.0
    } else if y < 26.0 {
        16.0 + 11.0 * (1.0 - ((y - 18.0) / 8.0).sqrt()).powi(2)
    } else {
        16.0 + 16.0 * ((y - 26.0) / 15.0).powi(2)
    };
    x <= edge
}

fn circle(x: f32, y: f32, cx: f32, cy: f32, radius: f32) -> f32 {
    ((x - cx).powi(2) + (y - cy).powi(2)).sqrt() - radius
}

#[cfg(test)]
mod tests {
    use super::*;
    use rune::{App, AppSpec, Env, Runtime};
    use crate::settings::Settings;
    use crate::state::{Client, Stats, Transport};

    fn connected(fps: f32) -> State {
        let mut state = State::new();
        state.settings = Settings::default();
        state.client = Some(Client {
            id: Some("8a41d0".into()),
            device: "Studio tablet".into(),
            transport: Transport::Usb,
            width_px: 2400,
            height_px: 1600,
            stream_width_px: 2400,
            stream_height_px: 1600,
            fps: 120,
        });
        state.stats = Some(Stats { fps, mbps: 11.2, rtt_ms: 3.8, skipped: 0 });
        state
    }

    fn runtime(state: State) -> Runtime<State> {
        let spec = AppSpec::<State>::new("Sidetab", (POPOVER_WIDTH, 420.0), State::new, popover_view);
        let mut rt =
            App::new(spec).init(move || state).headless_runtime((POPOVER_WIDTH, 420.0), Env::new(true, 1.0));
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
    fn the_popover_names_the_stream_and_its_numbers() {
        let rt = runtime(connected(118.0));
        assert_eq!(text_of(&rt, "tray-state-label"), "Streaming over USB-C");
        assert_eq!(text_of(&rt, "tray-name"), "Studio tablet");
        assert_eq!(text_of(&rt, "tray-meta"), "2400 × 1600 · 118 fps · 3.8 ms");
        for key in ["tray-disconnect", "tray-pair", "tray-open", "tray-settings", "tray-quit"] {
            assert!(rt.find(key).is_some(), "{key} is on the popover");
        }
        assert!(rt.find("tray-fps").is_some(), "the frame rate control shows");
    }

    #[test]
    fn a_disconnected_popover_says_so_and_still_offers_the_menu() {
        let mut state = State::new();
        state.client = None;
        state.engine = EngineState::Failed("exit 1".into());
        let rt = runtime(state);
        assert_eq!(text_of(&rt, "tray-state-label"), "Couldn't start");
        assert_eq!(text_of(&rt, "tray-name"), "No tablet");
        assert!(rt.find("tray-meta").is_none(), "no numbers without a stream");
        assert!(rt.find("tray-open").is_some());
    }

    #[test]
    fn picking_a_frame_rate_changes_the_setting() {
        let mut rt = runtime(connected(60.0));
        assert_eq!(rt.state.settings.fps, 60);
        let (x, y) = rt.find("segment2").expect("the 120 segment");
        rt.pointer_down(x, y);
        rt.pointer_up(x, y);
        rt.frame(0.1);
        assert_eq!(rt.state.settings.fps, 120);
    }

    #[test]
    fn the_three_icons_are_drawn_and_differ() {
        let idle = icon_rgba(IconState::Idle, 22);
        let streaming = icon_rgba(IconState::Streaming, 22);
        let attention = icon_rgba(IconState::Attention, 22);
        for (name, pixels) in [("idle", &idle), ("streaming", &streaming), ("attention", &attention)] {
            assert!(pixels.chunks(4).any(|p| p[3] > 0), "{name} paints something");
        }
        assert_ne!(idle, streaming, "a filled tablet reads differently from an outline");
        let badge = (5 * 22 + 17) * 4 + 3;
        assert_eq!(idle[badge], 0, "no badge while idle");
        assert!(attention[badge] > 200, "a badge while attention is needed: {}", attention[badge]);
    }

    #[test]
    fn the_icon_states_follow_the_stream_and_the_pairing_request() {
        let mut state = State::new();
        state.client = None;
        state.engine = EngineState::Ready;
        assert_eq!(IconState::from_state(&state), IconState::Idle);
        state.client = connected(60.0).client;
        assert_eq!(IconState::from_state(&state), IconState::Streaming);
        state.engine = EngineState::Failed("exit 1".into());
        assert_eq!(IconState::from_state(&state), IconState::Attention);
    }

    #[test]
    fn the_popover_stays_inside_the_designed_box() {
        let rt = runtime(connected(118.0));
        let rect = |key: &str| {
            rt.elements()
                .into_iter()
                .find(|node| node.key.as_deref() == Some(key))
                .map(|node| node.rect)
                .unwrap_or_else(|| panic!("no rect at {key}"))
        };
        let surface = rect("tray-popover");
        assert!(surface[2] <= POPOVER_WIDTH, "340 wide at most: {surface:?}");
        assert!(surface[3] <= 520.0, "520 tall at most: {surface:?}");
        let control = rect("tray-fps");
        assert!(control[0] + control[2] <= surface[0] + surface[2], "the segments fit: {control:?}");
    }

    #[test]
    fn the_popover_sits_under_the_icon_and_above_a_bottom_bar() {
        // A 2x menu bar at the top of a 2560x1440 display.
        let top = popover_origin([1268, 0, 48, 48], 2.0, ((0, 0), (2560, 1440)));
        assert_eq!(top.0, 1292 - 340, "centred under the icon");
        assert_eq!(top.1, 48 + 12, "at the icon's bottom edge plus a gap");

        // A taskbar icon at the bottom of the same display: the panel opens above it.
        let bottom = popover_origin([1268, 1392, 48, 48], 2.0, ((0, 0), (2560, 1400)));
        assert_eq!(bottom.1, 1392 - 12 - 674, "above the icon");

        // An icon near the right edge keeps the panel on screen.
        let edge = popover_origin([2540, 0, 20, 22], 1.0, ((0, 0), (2560, 1440)));
        assert_eq!(edge.0 + 340, 2560, "flush with the work area's right edge");
    }
}

