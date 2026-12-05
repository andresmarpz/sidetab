use std::io::Write;
use std::sync::{Mutex, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

static LOG_LOCK: OnceLock<Mutex<()>> = OnceLock::new();

pub fn log_line(message: &str) {
    let lock = LOG_LOCK.get_or_init(|| Mutex::new(()));
    let _guard = lock.lock().unwrap_or_else(|e| e.into_inner());
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default();
    let secs = now.as_secs() % 86_400;
    let hours = secs / 3600;
    let mins = (secs % 3600) / 60;
    let s = secs % 60;
    let ms = now.subsec_millis();
    let mut stderr = std::io::stderr().lock();
    let _ = writeln!(stderr, "[{:02}:{:02}:{:02}.{:03}] {}", hours, mins, s, ms, message);
}

#[macro_export]
macro_rules! slog {
    ($($arg:tt)*) => {
        $crate::log::log_line(&format!($($arg)*))
    };
}
