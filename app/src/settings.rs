//! The app's saved display settings.

use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};

pub const SCALES: [f32; 4] = [1.0, 1.25, 1.5, 2.0];
pub const FRAME_RATES: [u32; 3] = [30, 60, 120];
pub const BITRATES: [u32; 4] = [15, 30, 50, 80];
pub const QUALITY_LABELS: [&str; 4] = ["Saver", "High", "Max", "USB max"];

/// Which the engine gives up first when the tablet's decoder cannot do both:
/// the native stream size, or the requested frame rate.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Prefer {
    Sharpness,
    Smoothness,
}

impl Prefer {
    /// Unknown saved values read as the default.
    fn parse(raw: &str) -> Prefer {
        if raw == "smoothness" { Prefer::Smoothness } else { Prefer::Sharpness }
    }

    pub fn protocol(self) -> &'static str {
        match self {
            Prefer::Sharpness => "sharpness",
            Prefer::Smoothness => "smoothness",
        }
    }

    pub fn index(self) -> usize {
        match self {
            Prefer::Sharpness => 0,
            Prefer::Smoothness => 1,
        }
    }
}

impl<'de> Deserialize<'de> for Prefer {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Prefer, D::Error> {
        let raw = String::deserialize(deserializer)?;
        Ok(Prefer::parse(&raw))
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Position {
    Auto,
    Left,
    Right,
}

impl Position {
    pub fn protocol(self) -> &'static str {
        match self {
            Position::Auto => "auto",
            Position::Left => "left",
            Position::Right => "right",
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Settings {
    pub scale: f32,
    pub fps: u32,
    pub bitrate_mbps: u32,
    pub prefer: Prefer,
    pub idle_refresh: bool,
    /// Whether the engine may lower the stream resolution while the screen moves.
    #[serde(default = "default_true")]
    pub dynamic_resolution: bool,
    /// Whether UI changes are sent as exact pixels instead of H.264.
    #[serde(default = "default_true")]
    pub regions: bool,
    /// Whether a tablet that offers it draws into its scan-out buffer (low-latency present).
    pub front_buffer: bool,
    /// Whether the virtual display runs at 120 Hz while updates are small (experimental).
    #[serde(default)]
    pub high_refresh: bool,
    pub position: Position,
    /// Whether the Advanced disclosure stays open.
    pub advanced: bool,
    /// Onboarding finished (or skipped because tablets were already paired).
    pub onboarded: bool,
}

fn default_true() -> bool {
    true
}

impl Default for Settings {
    fn default() -> Self {
        Settings {
            scale: 2.0,
            fps: 60,
            bitrate_mbps: 50,
            prefer: Prefer::Sharpness,
            idle_refresh: true,
            dynamic_resolution: true,
            regions: true,
            front_buffer: false,
            high_refresh: false,
            position: Position::Auto,
            advanced: false,
            onboarded: false,
        }
    }
}

fn nearest<T: Copy + PartialOrd>(values: &[T], wanted: T, distance: impl Fn(T, T) -> T) -> T {
    values
        .iter()
        .copied()
        .min_by(|a, b| distance(*a, wanted).partial_cmp(&distance(*b, wanted)).unwrap_or(std::cmp::Ordering::Equal))
        .unwrap_or(wanted)
}

/// Unique per write, so the background saver and shutdown cannot share one temp file.
fn next_tmp() -> u64 {
    static NEXT: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    NEXT.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
}

impl Settings {
    pub fn dir() -> Option<PathBuf> {
        crate::paths::data_dir()
    }

    pub fn path() -> Option<PathBuf> {
        Settings::dir().map(|d| d.join("settings.json"))
    }

    /// Reads the saved settings, falling back to defaults when the file is absent or unreadable.
    pub fn load() -> Settings {
        let saved = Settings::path()
            .and_then(|path| std::fs::read_to_string(path).ok())
            .and_then(|text| serde_json::from_str::<Settings>(&text).ok())
            .unwrap_or_default();
        saved.sanitized()
    }

    fn sanitized(mut self) -> Settings {
        self.scale = nearest(&SCALES, self.scale, |a, b| (a - b).abs());
        self.fps = nearest(&FRAME_RATES, self.fps, |a, b| a.abs_diff(b));
        // The old presets keep their meaning: Saver was 10, Balanced 20, Max 40 Mbps.
        self.bitrate_mbps = match self.bitrate_mbps {
            10 => 15,
            20 => 30,
            40 => 50,
            other => nearest(&BITRATES, other, |a, b| a.abs_diff(b)),
        };
        self
    }

    pub fn save(&self) {
        let Some(dir) = Settings::dir() else { return };
        let _ = Settings::save_in(&dir, self);
    }

    /// Writes beside the real file and renames it into place, so a crash never leaves a
    /// half-written settings.json.
    fn save_in(dir: &Path, settings: &Settings) -> std::io::Result<()> {
        let Ok(text) = serde_json::to_string_pretty(settings) else {
            return Err(std::io::Error::other("settings do not serialize"));
        };
        std::fs::create_dir_all(dir)?;
        let tmp = dir.join(format!("settings.json.tmp.{}", next_tmp()));
        std::fs::write(&tmp, text + "\n")?;
        std::fs::rename(&tmp, dir.join("settings.json"))
    }

    pub fn scale_index(&self) -> usize {
        SCALES.iter().position(|s| (*s - self.scale).abs() < 0.001).unwrap_or(3)
    }

    pub fn fps_index(&self) -> usize {
        FRAME_RATES.iter().position(|f| *f == self.fps).unwrap_or(1)
    }

    pub fn bitrate_index(&self) -> usize {
        BITRATES.iter().position(|b| *b == self.bitrate_mbps).unwrap_or(2)
    }

    pub fn prefer_index(&self) -> usize {
        self.prefer.index()
    }

    pub fn position_index(&self) -> usize {
        match self.position {
            Position::Auto => 0,
            Position::Left => 1,
            Position::Right => 2,
        }
    }
}

/// Writes settings on a background thread, collapsing bursts into one write.
pub struct Saver {
    tx: std::sync::mpsc::Sender<Settings>,
}

impl Saver {
    pub fn new() -> Saver {
        let (tx, rx) = std::sync::mpsc::channel::<Settings>();
        std::thread::Builder::new()
            .name("settings-save".into())
            .spawn(move || {
                while let Ok(mut next) = rx.recv() {
                    while let Ok(later) = rx.try_recv() {
                        next = later;
                    }
                    next.save();
                }
            })
            .ok();
        Saver { tx }
    }

    pub fn save(&self, settings: &Settings) {
        let _ = self.tx.send(settings.clone());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn saved_settings_take_the_engine_defaults_and_snap_to_values_it_accepts() {
        let empty: Settings = serde_json::from_str("{}").expect("missing fields fall back to defaults");
        assert_eq!((empty.scale, empty.fps, empty.bitrate_mbps), (2.0, 60, 50));
        assert_eq!((empty.prefer, empty.idle_refresh), (Prefer::Sharpness, true));
        assert!(empty.dynamic_resolution, "settings from before the key let the engine scale");
        assert!(empty.regions, "a settings file from before the key wants exact UI updates");
        assert!(!empty.front_buffer, "a settings file from before the key queues buffers");
        assert!(!empty.high_refresh, "a settings file from before the key stays at the stream rate");
        assert_eq!(empty.position, Position::Auto);
        assert!(!empty.advanced, "the Advanced disclosure starts closed");

        let edited: Settings = serde_json::from_str(r#"{"scale":1.3,"fps":50,"bitrate_mbps":33,"prefer":"smoothness","dynamic_resolution":false,"regions":false,"front_buffer":true,"high_refresh":true,"position":"left","advanced":true}"#)
            .expect("partial settings");
        assert_eq!((edited.prefer, edited.idle_refresh), (Prefer::Smoothness, true));
        assert!(!edited.dynamic_resolution, "a saved off switch stays off");
        assert!(!edited.regions, "a saved off exact-updates switch stays off");
        assert!(edited.front_buffer, "a saved on low-latency present switch stays on");
        assert!(edited.high_refresh, "a saved 120 Hz switch stays on");
        assert!(edited.advanced, "an open disclosure is remembered");
        let snapped = edited.sanitized();
        assert_eq!((snapped.scale, snapped.fps, snapped.bitrate_mbps), (1.25, 60, 30));
        assert_eq!(snapped.position, Position::Left);
    }

    #[test]
    fn settings_from_before_the_new_options_migrate_to_the_nearest_preset() {
        let old: Settings =
            serde_json::from_str(r#"{"scale":1.0,"fps":30,"bitrate_mbps":40,"position":"right"}"#).expect("old settings");
        let migrated = old.sanitized();
        assert_eq!((migrated.scale, migrated.fps), (1.0, 30));
        assert!(migrated.regions, "a missing regions key means exact UI updates are on");
        assert!(!migrated.front_buffer, "a missing front-buffer key means queue mode");
        assert!(!migrated.high_refresh, "a missing high_refresh key means 120 Hz stays off");
        assert_eq!(migrated.bitrate_mbps, 50, "the old Max preset stays Max");
        assert_eq!((migrated.prefer, migrated.idle_refresh), (Prefer::Sharpness, true));
        assert_eq!(migrated.position, Position::Right);

        for (before, after) in [(10, 15), (20, 30), (40, 50), (12, 15), (70, 80)] {
            let settings = Settings { bitrate_mbps: before, ..Settings::default() }.sanitized();
            assert_eq!(settings.bitrate_mbps, after, "{before} Mbps snapped to {after} Mbps");
        }

        let unknown: Settings =
            serde_json::from_str(r#"{"prefer":"crisp","idle_refresh":false}"#).expect("unknown prefer still reads");
        assert_eq!((unknown.prefer, unknown.idle_refresh), (Prefer::Sharpness, false));
    }

    #[test]
    fn a_save_replaces_the_file_in_one_step() {
        let dir = std::env::temp_dir().join(format!("sidetab-settings-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).expect("temp dir");
        let path = dir.join("settings.json");
        std::fs::write(&path, "old\n").expect("seed the file");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mut readonly = std::fs::metadata(&path).expect("metadata").permissions();
            readonly.set_mode(0o400);
            std::fs::set_permissions(&path, readonly).expect("make it read only");
        }

        let settings = Settings { scale: 1.25, ..Settings::default() };
        Settings::save_in(&dir, &settings).expect("a writable folder replaces the file in one rename");
        let saved = std::fs::read_to_string(&path).expect("read back");
        assert!(saved.contains("\"scale\": 1.25"), "{saved}");
        let leftovers: Vec<String> = std::fs::read_dir(&dir)
            .expect("read the folder")
            .filter_map(|entry| entry.ok().map(|entry| entry.file_name().to_string_lossy().into_owned()))
            .filter(|name| name.starts_with("settings.json.tmp"))
            .collect();
        assert!(leftovers.is_empty(), "no temporary file is left behind: {leftovers:?}");

        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mut writable = std::fs::metadata(&path).expect("metadata").permissions();
            writable.set_mode(0o644);
            std::fs::set_permissions(&path, writable).expect("restore");
        }
        #[cfg(not(unix))]
        {
            let mut writable = std::fs::metadata(&path).expect("metadata").permissions();
            writable.set_readonly(false);
            std::fs::set_permissions(&path, writable).expect("restore");
        }
        let _ = std::fs::remove_dir_all(&dir);
    }
}
