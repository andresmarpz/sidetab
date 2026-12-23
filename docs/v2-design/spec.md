# Sidetab app v2: design spec

Status: design only, iteration 2. No code changed.
> Historical design record: this spec names Rune and rune-kit because the panel was first
> designed for that toolkit. The implemented panel is the Blood package `panel` in `app/`
> (`app/*.blood` and `app/native/`). Rune component names below are design history.
Paper: file "Rune Kit", page "Sidetab App v2". The page "Sidetab App v1" is kept as a reference.
Toolkit: Rune and rune-kit at rev `ab1a2a6`. Screens use only rune-kit default components, layout containers, kit type styles and kit tokens. Two things are drawn by the app: the device illustrations (plain shapes) and one icon (the gear, see [Gaps](#6-gaps)). Anything else the kit lacks is listed under Gaps, not faked.

## What changed from v1

- **No glows, status dots or pills.** State is now shown in two places:
  - a small label above the name ("Streaming over USB-C", "Connecting…", "Not connected");
  - the device art: its screen is lit while streaming and off otherwise.
- **Every container is raised.** Cards use the kit surface with a hairline ring and a soft shadow, so they never blend into the page. The dark style is the same as the kit Card. In light mode, cards are white on #F5F5F7.
- **Fewer settings.** Position, Priority and Exact pixels are gone. Home keeps only Size and Frame rate. The "All settings" footer is gone because the gear covers it.
- **Device cards:**
  - 16 pt padding;
  - name, then "Model · resolution";
  - a footer with the status on the left ("In use · USB-C" or "Seen yesterday");
  - Neutral "Connect" and a Neutral more-menu `IconButton` (outline-dots) on the right. Forget lives in that menu.
- **Hero:**
  - stats sit in one row (value over label, no dividers);
  - Disconnect is right-aligned on the same row;
  - latency stays neutral and never turns green or amber.
- **New onboarding flow.** "Get the tablet app" (a Play Store QR code) replaces "Enable USB debugging". Connecting offers Wi-Fi (QR) first, or USB with any cable and no developer settings.
- **Gear:** the kit's hexagonal settings glyph was replaced by an app-defined cog.
- **Rebuilt light mode** (see section 7).

## Iteration 2b: device art and copy

**Device art.** Every tablet and laptop drawing was redrawn in the style of an iPad or Galaxy Tab. They are still plain shapes and no product's likeness is copied.

| Part | How it's drawn |
|---|---|
| Chassis | Space-grey aluminium edge (vertical metal gradient), plus a contact shadow and a soft drop shadow |
| Bezel | Black glass with a 0.5 pt inner highlight |
| Hardware | Front camera centred on the long top edge; volume and power keys on the top edge |
| Screen | Rounded corners and a diagonal glass reflection |
| Lit screen | Blue wallpaper, a macOS menu bar strip, and two windows: a code editor and a design canvas with traffic lights |
| Off screen | Near-black glass, reflection only |
| Connecting | Wallpaper at 50 % (pulses 0.35↔0.8) |
| Variants | iPad-style (rounder corners, "Studio tablet") and Galaxy-style (squarer, thinner bezel, "Sketch pad"), so two cards are easy to tell apart |

Sizes:
- hero 148×100;
- card 116×78;
- popover 58×40;
- onboarding stage: tablet 168×114 next to a laptop with a 240×154 lid. The laptop has a notch, dock and thumb-notch base, and one window spans from the Mac onto the tablet.

In Rune this is the one custom-drawn element: an app widget on `canvas`, or a pre-rendered image per state.

**Copy.** A pass judged by Gemini 4 Neon (`v2-review/copy-review.md`), then edited by hand. The rule: a label plus a control is enough; help text stays only where it prevents a mistake ("120 Hz needs USB", "Both need to be on the same network").
- Removed:
  - the Welcome body;
  - the permissions, driver and Play Store explanations;
  - "updates by itself";
  - "Listening on USB and Wi-Fi";
  - "Starting the virtual display…";
  - "The engine exited…";
  - every Settings subtitle that restated its row;
  - "Tablets can still pair meanwhile";
  - the empty-state explainer.
- Shortened:
  - "Two permissions, once" → "Permissions";
  - "USB cable" → "USB";
  - "I'll connect later" → "Connect later";
  - "Engine stopped" → "Couldn't start";
  - "Exit code 1 · retrying in 8 s" → "Retrying in 8 s";
  - "Restart engine" → "Restart";
  - the pairing dialog to one line. Its old wording also had the direction backwards.
- Kept against the review:
  - "Quit Sidetab", because the macOS convention names the app;
  - "Couldn't start" instead of the vaguer "Error".

## 1. Artboards

| Row (y) | Artboard | What it shows |
|---|---|---|
| Onboarding (0) | 1.1 Welcome | Mac and tablet art, title, "Get started", step dots |
| | 1.2 Permissions (macOS), step 1 | Screen Recording and Accessibility rows with kit icon tiles, a one-line reason each, "Allowed" (circle-check) or "Open System Settings" |
| | 1.3 Display driver (Windows), step 1 | Driver install card with Progress |
| | 1.4 Get the tablet app, step 2 | Play Store QR code in a raised panel, "I have it, continue" |
| | 1.5 Connect over Wi-Fi, step 3 | Segmented Wi-Fi / USB control (Wi-Fi first), pairing QR code, "192.168.1.20:7310 · expires in 4:52" |
| | 1.5b Connect over USB, step 3 | "Plug in any USB-C cable", waiting state, no developer settings |
| | 1.6 Success | Tablet lit, "You're set", two first preferences, "Open Sidetab" |
| Core (1000) | 2.1 Home: streaming over USB | Hero, tablets, Display (Size, Frame rate), scroll fades, 520×720 |
| | 2.3 Connection hero: all states | A idle · B connecting (Spinner) · C USB · D Wi-Fi with AirDrop hint · E engine stopped (log well) |
| | 3.1 Settings | Display, Connection, General, About |
| | 4.1 Menu bar popover | Compact hero, tablet list, Frame rate, Open / Settings… / Quit, tray icon states |
| Edge (2600) | 5.1 Pairing request | Scrim plus kit Dialog: 6-digit code, Allow / Deny, expiry |
| | 5.2 Driver missing (Windows) | Windows titlebar, warning label, "Get driver" |
| | 5.3 Engine stopped | Hero state E in context: exit reason, "Restart engine", "Copy log" |
| | 5.4 No tablets yet | Dashed empty area, "Pair a tablet" |
| Light (3520) | 1.7 Welcome · 2.4 Home · 3.2 Settings | Light theme of the key screens |

The entrance storyboard (v1, artboard 1.0) is still valid apart from the glow (see section 4). It was not redrawn.

## 2. Information architecture

**Home** is one scrolling page. Its titlebar holds the title and a gear `IconButton` (GhostMuted). From top to bottom:

1. **Connection hero.**
   - Left: device art. Right: state label, name (22/28), and "Model · side of the Mac".
   - Stats row: resolution / refresh, fps / Mbps, latency.
   - Primary action on the right of the same row. It changes with the state:

     | State | Action |
     |---|---|
     | Idle | Connect |
     | Connecting | Cancel |
     | Streaming | Disconnect |
     | Error | Restart engine |

   - In state D only, the AirDrop notice appears as a muted info line inside the hero.
2. **Tablets.** A 2-column grid of device cards (described in "What changed"). "Pair tablet…" is a Neutral button in the section header.
3. **Display.** Size (More space / Balanced / Larger text / Largest) and Frame rate (30 / 60 / 120, with "120 Hz needs USB" as help text).

**Settings** is a page pushed inside the same window, with a back chevron.

| Group | Rows |
|---|---|
| Display | Size · Frame rate · Quality (Saver / High / Max / USB max) |
| Connection | This Mac's name (Rename) · Pair over Wi-Fi (Show QR code) · Tablet app ("Version 0.1.0 on Studio tablet" / "Get the app…") |
| General | Open at login (`LoginItemStatus`; `RequiresApproval` shows "Needs approval") · Show in menu bar · Hide Dock icon when closed (macOS only) |
| About | Sidetab version, engine state, virtual display |

Removed: Position (Remember is now always on), Priority, Exact pixels when still.

**Menu bar / tray popover** (4.1):
- compact hero (label, name, fps · latency, Disconnect);
- tablets in the kit `Menu` item style;
- the Frame rate segmented control;
- "Open Sidetab", "Settings…", "Quit".

The tray icon is a template image with three states: outline tablet (idle), filled tablet (streaming), and tablet with a badge (attention).

## 3. Window sizes

| | Size (pt) | Rune |
|---|---|---|
| Default | 520 × 720 | `AppSpec.size` |
| Minimum | 480 × 600 | `AppSpec.min_size` |
| Maximum | 600 × 960 | `WindowOptions { max_size, .. }` via `App::window_options` (`rune/src/app/options.rs:153`). There is no builder method for it. |
| Tray popover | 340 × fit (≤ 520) | borderless `WindowOptions::launcher_panel()` under `Tray::rect()` |

The layout uses 20 pt gutters and a content column capped at 560. The device grid drops to 1 column below 500 pt.

## 4. Motion

All motion uses `rune-motion`. With reduced motion, use `Spring::NONE`, keep opacity and drop offsets.

**Onboarding entrance** (first launch only):

| # | Time | What happens | Curve |
|---|---|---|---|
| 1 | 0 ms | Empty page; the system window-open animation plays | n/a |
| 2 | 120 → 520 ms | Laptop: y 16→0, opacity 0→1 | `Spring::SMOOTH` |
| 3 | 360 → 840 ms | Tablet: x 32→0 and opacity; screen still off | `Spring::new(0.45 s, 0.12)` |
| 4 | 700 → 1100 ms | Tablet screen lights up (off → lit gradient cross-fade); the shared window wipes across the gap (`Transition::reveal`) | Tween 240 ms `EASE_OUT` |
| 5 | 900 → 1400 ms | Title, body, then CTA: y 8→0 and opacity, 60 ms stagger; CTA scale 0.96→1 | Tween 280 ms `ENTER`; CTA `Spring::SNAPPY` |

There is no glow bloom in v2. The lit screen is the payoff.

**Between onboarding steps:** the outgoing page moves x −12 and fades while the incoming one arrives from x +12. Tween 220 ms `EASE_IN_OUT`.

**Home:**
- Connecting: the screen pulses 0.35↔0.8 in a 1.6 s loop, with a kit `Spinner` next to the state label.
- Connected: the screen cross-fades from off to lit in 240 ms `EASE_OUT`.
- State label: cross-fade 160 ms. Stats update without animation.
- Forget (from the more-menu): the card scales to 0.98 and fades out in 180 ms `EXIT`, then the grid reflows.

**Settings push:** x +24 and opacity, `Spring::SNAPPY`. Back reverses it.
**Popover:** opacity and y −4→0, 140 ms `ENTER`.
**Pairing dialog:** kit `Dialog` entrance; the expiry counts down with `Progress`.

## 5. Kit components per screen

| Screen | rune-kit / Rune |
|---|---|
| All | `WindowTitlebar`, `IconButton` GhostMuted (gear, chevron-left), `El::scroll_edge_fade` (12 / 32 pt), `Card` |
| 1.1 / 1.6 | `Button` Contrast large, step dots (layout boxes) |
| 1.2 | `Card`, `ListRow`, `Icon` (monitor, select-element, circle-check), `Button` Neutral |
| 1.3 | `Card`, `Progress`, `Button` Contrast / Ghost |
| 1.4 | `Card`, QR via `El::pixels`, `Button` Contrast |
| 1.5 / 1.5b | `SegmentedControl`, `Card`, QR via `El::pixels`, `Skeleton` (loading), `Spinner`, `Button` Neutral ("New code") |
| 2.x Home | `Card`, `SegmentedControl` ×2, `Button` Neutral / Large, `IconButton` Neutral (outline-dots) opening a `Menu`, `Spinner` |
| 3.x Settings | `Card`, `SegmentedControl` ×3, `Switch` ×3, `Button` Large ×3, `Divider` |
| 4.1 | `Popover` surface, `Menu` items, `SegmentedControl`, `Divider` |
| 5.1 | `Dialog`, `Button` Contrast / Neutral, `Progress` |
| 5.2 | `Card`, `Icon` warning, `Button` |
| 5.3 | `Card`, `Button` (Restart engine, Neutral "Copy log", `Icon` copy), mono type style |
| 5.4 | `Card` with dashed border, `Button` Contrast |

## 6. Gaps

1. **No Sheet component.** Settings is a pushed page instead.
2. **No title or display type styles** (the kit stops at 14 px). Titles use the medium weight at 22/28 and 24/30. These should be proposed to rune-kit as `title` / `display`.
3. **The kit settings glyph is a hexagonal nut, not a cog.** v2 uses an app-defined Lucide-style cog: viewBox 24, stroke 1.5, text-muted. It would ship as an app `Icon`, or be proposed to rune-kit as `settings`.
4. **No wifi / usb / tablet / qr glyphs.** The kit has a full icon catalog, but none of these. (v1 said "42 glyphs"; that was wrong.) Workarounds:
   - text labels ("USB-C", "Wi-Fi");
   - shape-drawn device art;
   - an app template image for the tray.
5. **No tray-anchored popover API.** On tray click, read `Tray::rect()` and open a borderless `launcher_panel` there. On Linux `rect()` is `None`, so use the tray menu only.
6. **No `max_size` builder.** Use `WindowOptions.max_size` via `App::window_options`.
7. **No light tokens in the Paper kit.** Light artboards use literal values (section 7). In Rune, the theme supplies them.
8. **Hide Dock icon is macOS only.** Hide the row on Windows.

## 7. Light palette (Paper literals)

| Role | Value |
|---|---|
| page | #F5F5F7 |
| surface (cards, buttons, selected segment) | #FFFFFF |
| text / muted | #1A1C1F / #606369 |
| hairline | #0000000F |
| segmented track | #F0F1F4 |
| switch on / off | #2F7FE3 / #14161B33 |
| step dot inactive | #14161B1F |
| card shadow | `#00000012 0 1px 2px, #0000001A 0 0 0 .5px, #0000000A 0 4px 12px` (no white inset) |
| button shadow | `#00000014 0 1px 1.5px, #00000026 0 0 0 .5px` |
| off screen | `linear-gradient(150deg, #3A3D44, #26282D 50%, #1E2024)` |

Device bezels stay dark in both themes, because tablets are dark objects. There is no grey well behind the art.

## 8. Open questions

1. **USB without developer settings.** This needs a transport that does not use adb: Android Open Accessory (AOA), or the app opening a USB connection itself. If that is not feasible, 1.5b goes back to a "turn on USB debugging" sub-step and Wi-Fi stays the default.
2. **Desktop-initiated Wi-Fi connect.** Can the desktop connect to a Wi-Fi tablet that is not currently streaming? If not, "Connect" on that card becomes "Open Sidetab on the tablet".
3. Should Quality also appear on Home, next to Size and Frame rate?
4. Should the custom cog ship as an app icon, or be upstreamed to rune-kit?
5. Is a maximum window size of 600×960 acceptable?
6. Should returning users with zero tablets see onboarding again, or the empty Home (5.4)?
