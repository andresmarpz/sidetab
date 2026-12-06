//! First-run onboarding: Welcome → Permissions (macOS) / Driver (Windows) → Get the app →
//! Connect (Wi-Fi QR or USB) → Success.
//! STUB from the scaffold: the onboarding worker owns this file.

use rune::{Cx, El, col, text};
use rune_kit::Kit;

use crate::nav::Step;
use crate::state::State;

pub fn view(_s: &State, step: Step, k: &Kit, _cx: &mut Cx<State>) -> El {
    col().key("onboarding").w_full().grow(1.0).items_center().center_y().child(
        text(format!("{step:?}")).font(k.ty.body_medium).color(k.c.text_base),
    )
}
