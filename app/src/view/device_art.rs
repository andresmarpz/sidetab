//! Detailed device illustrations (tablet, laptop) drawn from plain shapes.
//!
//! Sizes, radii, gradient stops and shadows follow `docs/v2-design/device-art-reference.py`,
//! the generator the v2 screens were drawn from. Everything here is decoration: the root is
//! accessibility-hidden and nothing takes input.

use rune::color::hex;
use rune::{Color, El, Shadow, col, el};
use rune_kit::Kit;

/// What the tablet's screen shows.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Screen {
    /// Streaming: wallpaper, menu bar strip and two windows.
    Lit,
    /// Dark glass with only the reflection.
    Off,
    /// Wallpaper at reduced opacity (the caller may animate it 0.35↔0.8).
    Connecting,
    /// Onboarding stage: a window continues in from the left edge (spanning from the Mac).
    Continues,
}

/// Chassis style, so two paired tablets read as different devices.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Model {
    /// Rounder corners.
    Ipad,
    /// Squarer corners, thinner bezel.
    Galaxy,
}

/// A landscape tablet `width` points wide; height is `width * TABLET_ASPECT`.
pub const TABLET_ASPECT: f32 = 100.0 / 148.0;

/// The design was drawn at half-point precision.
fn r(x: f32) -> f32 {
    (x * 2.0).round() / 2.0
}

fn deg(d: f32) -> f32 {
    d.to_radians()
}

fn c(s: &str) -> Color {
    hex(s).expect("a literal colour")
}

fn white(a: f32) -> Color {
    Color::WHITE.alpha(a)
}

/// Shadows soften on light surfaces; the devices themselves keep their colours.
fn shade(k: &Kit, a: f32) -> Color {
    Color::BLACK.alpha(if k.dark { a } else { a * 0.55 })
}

fn ring(radius: f32, inset: bool, color: Color) -> Shadow {
    Shadow { blur: 0.0, spread: radius, inset, color, ..Shadow::default() }
}

/// A landscape tablet `width` points wide, height `width * TABLET_ASPECT`.
pub fn tablet(k: &Kit, width: f32, screen: Screen, model: Model) -> El {
    let h = width * TABLET_ASPECT;
    let (radius, bezel) = match model {
        Model::Ipad => (r(h * 0.11), (h * 0.058).max(2.5)),
        Model::Galaxy => (r(h * 0.083), (h * 0.051).max(2.0)),
    };
    let bezel = r(bezel);
    let metal = match model {
        Model::Ipad => [
            (0.0, c("#76797F")),
            (0.14, c("#3B3D42")),
            (0.55, c("#26272B")),
            (0.92, c("#34363B")),
            (1.0, c("#55585E")),
        ],
        Model::Galaxy => [
            (0.0, c("#6E7177")),
            (0.14, c("#35373C")),
            (0.55, c("#212226")),
            (0.92, c("#2E3035")),
            (1.0, c("#4C4F55")),
        ],
    };

    let mut chassis = el()
        .w(width)
        .h(h)
        .shrink_by(0.0)
        .radius(radius)
        .linear_gradient(deg(180.0), metal)
        .box_shadow(Shadow {
            y: r(h * 0.1),
            blur: r(h * 0.2),
            spread: -r(h * 0.08),
            color: shade(k, 0.40),
            ..Shadow::default()
        })
        .box_shadow(Shadow { y: 1.0, blur: 2.0, color: shade(k, 0.25), ..Shadow::default() })
        .a11y_hidden();

    if width >= 100.0 {
        let key_h = r((h * 0.012).max(1.0));
        let volume = r(width * 0.12);
        let power = r(width * 0.07);
        let (volume_x, power_x) = match model {
            Model::Ipad => (r(width * 0.7), r(width * 0.1)),
            Model::Galaxy => (r(width * 0.78), r(width * 0.91)),
        };
        chassis = chassis
            .child(power_key(volume_x, -key_h, volume, key_h))
            .child(power_key(power_x, -key_h, power, key_h));
    }

    let sw = width - 2.0 - 2.0 * bezel;
    let sh = h - 2.0 - 2.0 * bezel;
    let screen_radius = (radius - 1.0 - bezel * 0.6).max(1.5);
    let cam = r((bezel * 0.42).max(1.5));

    let frame = el()
        .absolute(1.0, 1.0)
        .size(width - 2.0, h - 2.0)
        .radius((radius - 1.0).max(0.0))
        .fill(c("#050506"))
        .box_shadow(ring(0.5, true, white(0.10)))
        .child(camera((width - 2.0 - cam) / 2.0, (bezel - cam) / 2.0, cam))
        .child(screen_at(sw, sh, bezel, screen_radius, width < 80.0, screen));
    chassis.child(frame)
}

fn power_key(x: f32, y: f32, w: f32, h: f32) -> El {
    el()
        .absolute(x, y)
        .size(w, h + 0.5)
        .corners([h, h, 0.0, 0.0])
        .linear_gradient(deg(180.0), [(0.0, c("#6A6D73")), (1.0, c("#3A3C40"))])
}

fn camera(x: f32, y: f32, size: f32) -> El {
    el()
        .absolute(x, y)
        .size(size, size)
        .radius(size / 2.0)
        .radial_gradient(
            [0.35, 0.35],
            [size * 0.92; 2],
            [(0.0, c("#3A4A6A")), (0.55, c("#0E1320")), (1.0, c("#050608"))],
        )
        .box_shadow(ring(0.5, false, white(0.08)))
}

fn screen_at(sw: f32, sh: f32, bezel: f32, radius: f32, simple: bool, state: Screen) -> El {
    let lit = matches!(state, Screen::Lit | Screen::Continues);
    let mut screen = el()
        .absolute(bezel, bezel)
        .size(sw, sh)
        .radius(radius)
        .clip_rounded(radius)
        .fill(c(if lit { "#1A2232" } else { "#0D0E10" }));

    if !lit {
        screen = screen.child(off_glass(sw, sh));
    }
    if state == Screen::Connecting {
        screen = screen.child(wallpaper(sw, sh).opacity(0.5));
    } else if lit {
        screen = screen.child(wallpaper(sw, sh));
    }

    if lit {
        if simple {
            screen = screen.child(el().absolute(0.0, 0.0).size(sw, r((sh * 0.06).max(3.0))).fill(Color::BLACK.alpha(0.30)));
            screen = screen.child(
                el()
                    .absolute(r(sw * 0.16), r(sh * 0.24))
                    .size(r(sw * 0.56), r(sh * 0.52))
                    .radius(2.0)
                    .fill(c("#232833"))
                    .box_shadow(ring(0.5, false, white(0.15))),
            );
        } else {
            screen = screen.child(menubar(sw, sh));
            if state == Screen::Continues {
                screen = screen.child(window(sw, r(sw * 0.42), r(sh * 0.16), r(sw * 0.50), r(sh * 0.50), WinKind::Editor));
                screen = screen.child(window(sw, -r(sw * 0.30), r(sh * 0.24), r(sw * 0.62), r(sh * 0.58), WinKind::Canvas));
            } else {
                screen = screen.child(window(sw, r(sw * 0.06), r(sh * 0.15), r(sw * 0.52), r(sh * 0.58), WinKind::Editor));
                screen = screen.child(window(sw, r(sw * 0.40), r(sh * 0.30), r(sw * 0.54), r(sh * 0.60), WinKind::Canvas));
            }
        }
    }

    screen.child(glass())
}

fn wallpaper(sw: f32, sh: f32) -> El {
    el()
        .pin(Some(0.0), Some(0.0), Some(0.0), Some(0.0))
        .fill(c("#1A2232"))
        .linear_gradient(deg(160.0), [(0.0, c("#1A2232")), (0.6, c("#0F131C")), (1.0, c("#0B0D12"))])
        .child(el().pin(Some(0.0), Some(0.0), Some(0.0), Some(0.0)).radial_gradient(
            [0.92, 1.05],
            [sw * 0.70, sh * 0.90],
            [(0.0, c("#4C6EF5")), (0.30, c("#2B3F8F")), (0.70, Color::TRANSPARENT)],
        ))
        .child(el().pin(Some(0.0), Some(0.0), Some(0.0), Some(0.0)).radial_gradient(
            [0.08, -0.10],
            [sw * 0.60, sh * 0.70],
            [(0.0, c("#3A6C8F")), (0.65, Color::TRANSPARENT)],
        ))
}

fn off_glass(sw: f32, sh: f32) -> El {
    el()
        .pin(Some(0.0), Some(0.0), Some(0.0), Some(0.0))
        .fill(c("#0D0E10"))
        .linear_gradient(deg(150.0), [(0.0, c("#1F2125")), (1.0, c("#0D0E10"))])
        .child(el().pin(Some(0.0), Some(0.0), Some(0.0), Some(0.0)).radial_gradient(
            [0.5, 0.4],
            [sw * 1.2, sh * 1.2],
            [(0.0, c("#1A1C20")), (0.70, c("#0C0D0F"))],
        ))
}

/// The diagonal glass reflection over the content.
fn glass() -> El {
    el().pin(Some(0.0), Some(0.0), Some(0.0), Some(0.0)).linear_gradient(
        deg(118.0),
        [(0.0, white(0.090)), (0.38, white(0.031)), (0.385, Color::TRANSPARENT)],
    )
}

fn menubar(sw: f32, sh: f32) -> El {
    let mb = r((sh * 0.06).max(3.0));
    let bh = r((mb * 0.32).max(1.0));
    let g = r((sw * 0.025).max(2.0));
    let mut left = el().items_center().gap(g);
    for (p, a) in [(0.03, 0.70), (0.06, 0.50), (0.04, 0.35), (0.05, 0.35)] {
        left = left.child(el().w(r(sw * p)).h(bh).radius(bh).fill(white(a)));
    }
    let mut right = el().items_center().gap(g);
    for p in [0.025, 0.025, 0.07] {
        right = right.child(el().w(r(sw * p)).h(bh).radius(bh).fill(white(0.50)));
    }
    el()
        .absolute(0.0, 0.0)
        .size(sw, mb)
        .fill(Color::BLACK.alpha(0.30))
        .items_center()
        .justify_between()
        .px(g)
        .child(left)
        .child(right)
}

#[derive(Clone, Copy)]
enum WinKind {
    Editor,
    Canvas,
}

fn window(sw: f32, x: f32, y: f32, w: f32, h: f32, kind: WinKind) -> El {
    let tb = r((h * 0.14).max(3.0));
    let d = r((sw * 0.018).max(1.0));
    let rad = r((sw * 0.022).max(1.5));
    let dot = r((tb * 0.4).max(1.5));
    let pad = r((tb * 0.35).max(1.5));
    let dot_gap = r((d * 0.9).max(1.0));
    let bg = match kind {
        WinKind::Editor => "#1C2029",
        WinKind::Canvas => "#232833",
    };

    let mut dots = el().items_center().gap(dot_gap);
    for dot_color in ["#FF5F57", "#FEBC2E", "#28C840"] {
        dots = dots.child(el().size(dot, dot).radius(dot / 2.0).fill(c(dot_color)));
    }
    let title = el()
        .w(w)
        .h(tb)
        .pl(pad)
        .items_center()
        .gap(dot_gap)
        .fill(white(0.039))
        .border_sides([0.0, 0.0, 0.5, 0.0], white(0.078))
        .child(dots);
    let body = match kind {
        WinKind::Editor => editor_body(w, h - tb),
        WinKind::Canvas => canvas_body(w, h - tb, rad),
    };
    let content = col()
        .pin(Some(0.0), Some(0.0), Some(0.0), Some(0.0))
        .clip_rounded(rad)
        .child(title)
        .child(body);

    el()
        .absolute(x, y)
        .size(w, h)
        .shrink_by(0.0)
        .radius(rad)
        .fill(c(bg))
        .box_shadow(ring(0.5, false, white(0.15)))
        .shadow(r((sw * 0.03).max(1.0)), r((sw * 0.08).max(2.0)), Color::BLACK.alpha(0.50))
        .child(content)
}

fn editor_body(w: f32, h: f32) -> El {
    let line_h = r((h * 0.045).max(1.0));
    let g = r((h * 0.06).max(1.5));
    let side_w = r(w * 0.26);
    let side_pad = r((g * 0.8).max(1.5));
    let side_w_content = side_w - 2.0 * side_pad;
    let code_w = w - side_w - 2.0 * g;

    let mut side = col().w(side_w).h(h).gap(g).py(g).px(side_pad).fill(Color::BLACK.alpha(0.15));
    for (p, a) in [(0.80, 0.18), (0.60, 0.12), (0.70, 0.12), (0.50, 0.12)] {
        side = side.child(el().w(r(side_w_content * p)).h(line_h).radius(line_h).fill(white(a)));
    }

    let mut code = col().w(code_w).h(h).gap(g).padding(g);
    for (p, color) in [
        (0.70, "#C792EA80"),
        (0.52, "#FFFFFF33"),
        (0.84, "#82AAFF80"),
        (0.40, "#FFFFFF26"),
        (0.66, "#C3E88D73"),
        (0.30, "#FFFFFF26"),
    ] {
        code = code.child(el().w(r(code_w * p)).h(line_h).radius(line_h).fill(c(color)));
    }

    el().w(w).h(h).child(side).child(code)
}

fn canvas_body(w: f32, h: f32, rad: f32) -> El {
    let ins = r((h * 0.08).max(2.0));
    let g = r((h * 0.06).max(1.5));
    let line_h = r((h * 0.045).max(1.0));
    let inspector_w = r(w * 0.22);
    let art_w = (w - 2.0 * ins - inspector_w - ins).max(0.0);
    let art_h = (h - 2.0 * ins).max(0.0);

    let art = el()
        .w(art_w)
        .h(art_h)
        .shrink_by(0.0)
        .radius(r(rad * 0.7).max(1.0))
        .radial_gradient(
            [0.30, 0.20],
            [art_w * 0.80, art_h * 0.90],
            [(0.0, c("#FFB86B")), (0.45, c("#F0648A")), (1.0, c("#6A4CE0"))],
        )
        .box_shadow(ring(0.5, true, white(0.12)));

    let mut inspector = col().w(inspector_w).h(art_h).gap(g);
    for (p, a) in [(0.90, 0.20), (0.60, 0.12), (0.75, 0.12), (0.45, 0.12)] {
        inspector = inspector.child(el().w(r(inspector_w * p)).h(line_h).radius(line_h).fill(white(a)));
    }

    el().w(w).h(h).padding(ins).gap(ins).child(art).child(inspector)
}

/// A laptop whose lid is `lid_width` points wide (lid height = lid_width * 154/240), with its base.
pub fn laptop(k: &Kit, lid_width: f32) -> El {
    let lh = lid_width * 154.0 / 240.0;
    let edge = 1.0;
    let bezel = r((lh * 0.045).max(4.0));
    let bezel_bottom = r(bezel * 1.6);
    let lid_radius = r(lh * 0.07);
    let base_radius = r(lh * 0.025);
    let sw = lid_width - 2.0 * edge - 2.0 * bezel;
    let sh = lh - 2.0 * edge - bezel - bezel_bottom;
    let screen_radius = (lh * 0.03).max(1.5);
    let base_w = r(lid_width * 1.16);
    let base_h = r((lh * 0.055).max(6.0));

    let lid = el()
        .w(lid_width)
        .h(lh)
        .shrink_by(0.0)
        .corners([lid_radius, lid_radius, base_radius, base_radius])
        .linear_gradient(deg(180.0), [(0.0, c("#7A7D83")), (0.10, c("#3E4045")), (1.0, c("#2A2B2F"))])
        .child(
            el()
                .absolute(edge, edge)
                .size(lid_width - 2.0 * edge, lh - 2.0 * edge)
                .corners([
                    (lid_radius - 1.0).max(0.0),
                    (lid_radius - 1.0).max(0.0),
                    (base_radius - 1.0).max(1.0),
                    (base_radius - 1.0).max(1.0),
                ])
                .fill(c("#050506"))
                .box_shadow(ring(0.5, true, white(0.10)))
                .child(laptop_screen(sw, sh, bezel, bezel_bottom, screen_radius, bezel)),
        );

    let thumb_w = r(lid_width * 0.16);
    let base = el()
        .w(base_w)
        .h(base_h)
        .shrink_by(0.0)
        .corners([1.0, 1.0, r(base_h * 0.9), r(base_h * 0.9)])
        .linear_gradient(deg(180.0), [
            (0.0, c("#9A9DA3")),
            (0.30, c("#5C5F65")),
            (0.75, c("#36383C")),
            (1.0, c("#1E1F22")),
        ])
        .box_shadow(Shadow {
            y: r(base_h * 1.2),
            blur: r(base_h * 2.0),
            spread: -r(base_h * 0.6),
            color: shade(k, 0.50),
            ..Shadow::default()
        })
        .child(
            el()
                .absolute(r((base_w - thumb_w) / 2.0), 0.0)
                .size(thumb_w, r(base_h * 0.4))
                .corners([0.0, 0.0, r(base_h * 0.4), r(base_h * 0.4)])
                .linear_gradient(deg(180.0), [(0.0, c("#2A2B2F")), (1.0, c("#4A4C51"))]),
        );

    col()
        .w(base_w)
        .h(lh + base_h)
        .shrink_by(0.0)
        .center()
        .a11y_hidden()
        .child(lid)
        .child(base)
}

fn laptop_screen(sw: f32, sh: f32, x: f32, y: f32, radius: f32, notch_band: f32) -> El {
    let notch_w = r(sw * 0.10);
    let notch_h = r(notch_band * 1.1);
    let cam = r(notch_h * 0.4);

    let dock_w = r(sw * 0.42);
    let dock_h = r((sh * 0.09).max(5.0));
    let icon = r(dock_h * 0.66);
    let colors = [
        ["#5AC8FA", "#007AFF"],
        ["#FFD60A", "#FF9F0A"],
        ["#30D158", "#248A3D"],
        ["#BF5AF2", "#5E5CE6"],
        ["#FF6482", "#FF375F"],
        ["#E5E5EA", "#8E8E93"],
        ["#64D2FF", "#0A84FF"],
    ];
    let mut icons = el().items_center().gap(r(icon * 0.3));
    for [top, bottom] in colors {
        icons = icons.child(
            el()
                .size(icon, icon)
                .radius(r(icon * 0.24))
                .linear_gradient(deg(160.0), [(0.0, c(top)), (1.0, c(bottom))]),
        );
    }
    let dock = el()
        .absolute(r((sw - dock_w) / 2.0), sh - r(sh * 0.025) - dock_h)
        .size(dock_w, dock_h)
        .radius(r(dock_h * 0.32))
        .fill(white(0.12))
        .box_shadow(ring(0.5, true, white(0.20)))
        .center()
        .child(icons);

    el()
        .absolute(x, y)
        .size(sw, sh)
        .radius(radius)
        .clip_rounded(radius)
        .fill(c("#1A2232"))
        .child(wallpaper(sw, sh))
        .child(menubar(sw, sh))
        .child(window(sw, r(sw * 0.07), r(sh * 0.14), r(sw * 0.44), r(sh * 0.50), WinKind::Editor))
        .child(window(sw, r(sw * 0.58), r(sh * 0.26), r(sw * 0.62), r(sh * 0.58), WinKind::Canvas))
        .child(dock)
        .child(glass())
        .child(
            el()
                .absolute((sw - notch_w) / 2.0, 0.0)
                .size(notch_w, notch_h)
                .corners([0.0, 0.0, r(notch_h * 0.5), r(notch_h * 0.5)])
                .fill(c("#050506"))
                .center()
                .child(
                    el().size(cam, cam).radius(cam / 2.0).radial_gradient(
                        [0.35, 0.35],
                        [cam * 0.92; 2],
                        [(0.0, c("#3A4A6A")), (1.0, c("#050608"))],
                    ),
                ),
        )
}

#[cfg(test)]
mod tests {
    use super::*;
    use rune::{Cx, Env, Runtime};

    #[derive(Clone, Copy)]
    enum Art {
        Tablet { width: f32, screen: Screen, model: Model },
        Laptop { lid: f32 },
    }

    fn art_view(art: &Art, _: &mut Cx<Art>) -> El {
        let k = Kit::neutral(true);
        let device = match *art {
            Art::Tablet { width, screen, model } => tablet(&k, width, screen, model),
            Art::Laptop { lid } => laptop(&k, lid),
        };
        el().key("art-frame").w_full().h_full().center().child(device)
    }

    fn rect_of(art: Art, size: (f32, f32)) -> [f32; 4] {
        let mut rt = Runtime::new(art, art_view, size, Env::new(true, 1.0));
        rt.frame(0.0);
        let elements = rt.elements();
        let frame = elements.iter().position(|e| e.key.as_deref() == Some("art-frame")).expect("the frame");
        elements.iter().find(|e| e.parent == Some(frame)).expect("the device art").rect
    }

    fn tablet_rect(width: f32, screen: Screen, model: Model) -> [f32; 4] {
        let size = (width + 32.0, width * TABLET_ASPECT + 32.0);
        rect_of(Art::Tablet { width, screen, model }, size)
    }

    #[test]
    fn every_tablet_state_and_model_keeps_the_design_size() {
        for width in [148.0, 116.0, 58.0] {
            for screen in [Screen::Lit, Screen::Off, Screen::Connecting, Screen::Continues] {
                for model in [Model::Ipad, Model::Galaxy] {
                    let rect = tablet_rect(width, screen, model);
                    assert!((rect[2] - width).abs() < 0.01, "{width} {screen:?} {model:?}: {}", rect[2]);
                    assert!(
                        (rect[3] - width * TABLET_ASPECT).abs() < 0.01,
                        "{width} {screen:?} {model:?}: {}",
                        rect[3]
                    );
                }
            }
        }
    }

    #[test]
    fn the_laptop_is_a_lid_wide_with_its_base_below() {
        let rect = rect_of(Art::Laptop { lid: 240.0 }, (320.0, 220.0));
        assert!((rect[2] - 278.5).abs() < 0.01, "base is 1.16 times the lid: {}", rect[2]);
        assert!((rect[3] - 162.5).abs() < 0.01, "lid 154 plus base 8.5: {}", rect[3]);
    }
}
