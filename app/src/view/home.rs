//! Home: connection hero, tablet cards, quick Display settings (Size, Frame rate).
//! STUB from the scaffold: the Home worker owns this file.

use rune::El;
use rune_kit::Kit;

use crate::state::State;

pub fn sections(s: &State, k: &Kit) -> Vec<El> {
    let mut out = Vec::new();
    if let Some(request) = &s.pair_request {
        out.push(super::pairing::pairing_card(request, k));
    }
    out.push(super::status::status_card(s, k));
    #[cfg(target_os = "macos")]
    out.extend(super::status::permissions_section(s, k));
    out.extend(super::status::driver_section(s, k));
    out.push(super::tablets::tablets_section(s, k));
    out.push(super::settings::display_section(s, k));
    out
}
