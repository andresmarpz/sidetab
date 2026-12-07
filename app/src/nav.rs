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

impl Step {
    /// Which of the four footer dots is lit: Welcome is the first, Success keeps the last.
    pub fn dot(self) -> usize {
        match self {
            Step::Welcome => 0,
            Step::Permissions | Step::Driver => 1,
            Step::GetApp => 2,
            Step::Connect | Step::Success => 3,
        }
    }
}

/// Which transport the Connect step shows. Wi-Fi (QR) is first.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum ConnectVia {
    #[default]
    Wifi,
    Usb,
}

impl ConnectVia {
    /// The segment the control draws selected.
    pub fn index(self) -> usize {
        match self {
            ConnectVia::Wifi => 0,
            ConnectVia::Usb => 1,
        }
    }

    pub fn from_index(index: usize) -> ConnectVia {
        if index == 1 { ConnectVia::Usb } else { ConnectVia::Wifi }
    }
}
