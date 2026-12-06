//! Where the window is: onboarding, Home or Settings. Shared by every view module.

/// The pushed page shown in the main window once onboarding is done.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Page {
    #[default]
    Home,
    Settings,
}

/// One onboarding step. Permissions shows on macOS and Driver on Windows; both are "step 1".
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Step {
    Welcome,
    Permissions,
    Driver,
    GetApp,
    Connect,
    Success,
}

/// Which transport the Connect step shows. Wi-Fi (QR) is first.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum ConnectVia {
    #[default]
    Wifi,
    Usb,
}
