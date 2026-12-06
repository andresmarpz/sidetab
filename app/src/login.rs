//! Open at login, through Rune's login-item module. Every call blocks, so callers run it on a
//! background thread.

use std::sync::Mutex;

use rune::login_item;
use rune::{LoginItemError, LoginItemOptions, LoginItemStatus};

const APP_ID: &str = "com.andresmarpz.sidetab";
const DISPLAY_NAME: &str = "Sidetab";
#[cfg(target_os = "macos")]
const AGENT_PLIST: &str = "com.andresmarpz.sidetab.login.plist";

pub fn login_item_options() -> LoginItemOptions {
    let options = LoginItemOptions::new().app_id(APP_ID).display_name(DISPLAY_NAME);
    #[cfg(target_os = "macos")]
    let options = options.macos_agent_plist(AGENT_PLIST);
    #[cfg(not(target_os = "macos"))]
    let options = options.arg("--login");
    options
}

pub fn read_status() -> LoginItemStatus {
    login_item::status_with(&login_item_options())
}

pub fn set(enabled: bool) -> Result<LoginItemStatus, LoginItemError> {
    login_item::set_enabled_with(enabled, &login_item_options())
}

/// Serialises toggles so each one reports the state the OS ended up in, never a stale result
/// that lands after a newer toggle.
static TOGGLE: Mutex<()> = Mutex::new(());

/// Sets the login item, then reads back what the OS reports, logging a failure.
pub fn set_and_read(enabled: bool) -> LoginItemStatus {
    let _guard = TOGGLE.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
    if let Err(error) = set(enabled) {
        eprintln!("login item: {error}");
    }
    read_status()
}

pub fn open_settings() -> Result<(), LoginItemError> {
    login_item::open_settings()
}
