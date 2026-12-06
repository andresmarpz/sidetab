use std::path::PathBuf;

pub const PRESET_SCALES: [f64; 4] = [1.0, 1.25, 1.5, 2.0];

#[derive(Debug, Clone, PartialEq)]
pub struct Settings {
    pub scale: f64,
    pub fps: u32,
    pub bitrate_mbps: f64,
    pub position: String,
    pub prefer: String,
    pub idle_refresh: bool,
    pub lossless: bool,
    pub dynamic_resolution: bool,
}

impl Default for Settings {
    fn default() -> Self {
        Self {
            scale: 2.0,
            fps: 60,
            bitrate_mbps: 50.0,
            position: "auto".to_string(),
            prefer: "sharpness".to_string(),
            idle_refresh: true,
            lossless: true,
            dynamic_resolution: true,
        }
    }
}

impl Settings {
    pub fn max_allowed_frame_qp(&self) -> u32 {
        if self.bitrate_mbps >= 40.0 {
            36
        } else if self.bitrate_mbps >= 20.0 {
            38
        } else {
            40
        }
    }
}

pub fn closest_preset(scale: f64) -> f64 {
    PRESET_SCALES
        .iter()
        .copied()
        .min_by(|a, b| (a - scale).abs().total_cmp(&(b - scale).abs()))
        .unwrap_or(scale)
}

#[derive(Debug, Clone)]
pub struct WatchdogArgs {
    pub parent_pid: u32,
    pub adapter_luid_low: u32,
    pub adapter_luid_high: i32,
    pub target_id: u32,
    pub disarm_event: String,
}

#[derive(Debug, Clone)]
pub struct Options {
    pub control_stdio: bool,
    pub data_dir: Option<PathBuf>,
    pub port: u16,
    pub no_bonjour: bool,
    pub serial: u32,
    pub fake_source: bool,
    pub software_encoder: bool,
    pub treat_loopback_as_wifi: bool,
    pub host_name: Option<String>,
    pub qr_ttl_seconds: u64,
    pub relaxed_handshake_limit: bool,
    pub settings: Settings,
    pub watchdog: Option<WatchdogArgs>,
}

impl Default for Options {
    fn default() -> Self {
        Self {
            control_stdio: false,
            data_dir: None,
            port: 7878,
            no_bonjour: false,
            serial: 1,
            fake_source: false,
            software_encoder: false,
            treat_loopback_as_wifi: false,
            host_name: None,
            qr_ttl_seconds: 120,
            relaxed_handshake_limit: false,
            settings: Settings::default(),
            watchdog: None,
        }
    }
}

pub fn parse_options(args: &[String]) -> Options {
    let mut opts = Options::default();
    let mut i = 1;
    while i < args.len() {
        let arg = args[i].as_str();
        let next = |idx: &mut usize| -> Option<&str> {
            *idx += 1;
            args.get(*idx).map(|s| s.as_str())
        };
        match arg {
            "--control-stdio" => opts.control_stdio = true,
            "--no-bonjour" => opts.no_bonjour = true,
            "--fake-source" => opts.fake_source = true,
            "--software-encoder" => opts.software_encoder = true,
            "--treat-loopback-as-wifi" => opts.treat_loopback_as_wifi = true,
            "--data-dir" => {
                if let Some(v) = next(&mut i) {
                    opts.data_dir = Some(PathBuf::from(v));
                }
            }
            "--name" => {
                if let Some(v) = next(&mut i) {
                    if !v.trim().is_empty() {
                        opts.host_name = Some(v.trim().to_string());
                    }
                }
            }
            "--port" => {
                if let Some(v) = next(&mut i) {
                    if let Ok(port) = v.parse::<u16>() {
                        opts.port = port;
                    }
                }
            }
            "--serial" => {
                if let Some(v) = next(&mut i) {
                    if let Ok(serial) = v.parse::<u32>() {
                        opts.serial = serial;
                    }
                }
            }
            "--qr-ttl-seconds" => {
                let value = next(&mut i);
                match value.and_then(|v| v.parse::<u64>().ok()) {
                    Some(seconds) if (1..=600).contains(&seconds) => {
                        opts.qr_ttl_seconds = seconds;
                    }
                    _ => {
                        eprintln!("--qr-ttl-seconds must be between 1 and 600");
                        std::process::exit(2);
                    }
                }
            }
            "--scale" => {
                if let Some(v) = next(&mut i) {
                    if let Ok(scale) = v.parse::<f64>() {
                        if (1.0..=4.0).contains(&scale) {
                            opts.settings.scale = scale;
                        }
                    }
                }
            }
            "--fps" => {
                if let Some(v) = next(&mut i) {
                    if let Ok(fps) = v.parse::<u32>() {
                        if (10..=120).contains(&fps) {
                            opts.settings.fps = fps;
                        }
                    }
                }
            }
            "--bitrate" => {
                if let Some(v) = next(&mut i) {
                    if let Ok(bitrate) = v.parse::<f64>() {
                        if (1.0..=200.0).contains(&bitrate) {
                            opts.settings.bitrate_mbps = bitrate;
                        }
                    }
                }
            }
            "--position" => {
                if let Some(v) = next(&mut i) {
                    let norm = v.to_ascii_lowercase();
                    if matches!(norm.as_str(), "auto" | "left" | "right") {
                        opts.settings.position = norm;
                    }
                }
            }
            "--prefer" => {
                if let Some(v) = next(&mut i) {
                    let norm = v.to_ascii_lowercase();
                    if matches!(norm.as_str(), "sharpness" | "smoothness") {
                        opts.settings.prefer = norm;
                    }
                }
            }
            "--no-idle-refresh" => opts.settings.idle_refresh = false,
            "--no-lossless" => opts.settings.lossless = false,
            "--no-dynamic-resolution" => opts.settings.dynamic_resolution = false,
            "--watchdog-detach" => {
                let parent_pid = next(&mut i).and_then(|v| v.parse::<u32>().ok());
                let lo = next(&mut i).and_then(|v| v.parse::<u32>().ok());
                let hi = next(&mut i).and_then(|v| v.parse::<i32>().ok());
                let target = next(&mut i).and_then(|v| v.parse::<u32>().ok());
                let event = next(&mut i).map(|v| v.to_string());
                if let (Some(parent_pid), Some(adapter_luid_low), Some(adapter_luid_high), Some(target_id), Some(disarm_event)) =
                    (parent_pid, lo, hi, target, event)
                {
                    opts.watchdog = Some(WatchdogArgs {
                        parent_pid,
                        adapter_luid_low,
                        adapter_luid_high,
                        target_id,
                        disarm_event,
                    });
                }
            }
            _ => {}
        }
        i += 1;
    }
    opts
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_all_cli_flags() {
        let args: Vec<String> = [
            "sidetab-engine",
            "--control-stdio",
            "--no-bonjour",
            "--fake-source",
            "--port",
            "7879",
            "--data-dir",
            "/tmp/sd",
            "--scale",
            "1.5",
            "--fps",
            "120",
            "--bitrate",
            "65",
            "--position",
            "LEFT",
            "--prefer",
            "smoothness",
            "--no-idle-refresh",
            "--no-lossless",
            "--no-dynamic-resolution",
            "--qr-ttl-seconds",
            "2",
        ]
        .iter()
        .map(|s| s.to_string())
        .collect();
        let opts = parse_options(&args);
        assert!(opts.control_stdio);
        assert!(opts.no_bonjour);
        assert!(opts.fake_source);
        assert_eq!(opts.port, 7879);
        assert_eq!(opts.data_dir, Some(PathBuf::from("/tmp/sd")));
        assert_eq!(opts.settings.scale, 1.5);
        assert_eq!(opts.settings.fps, 120);
        assert_eq!(opts.settings.bitrate_mbps, 65.0);
        assert_eq!(opts.settings.position, "left");
        assert_eq!(opts.settings.prefer, "smoothness");
        assert!(!opts.settings.idle_refresh);
        assert!(!opts.settings.lossless);
        assert!(!opts.settings.dynamic_resolution);
        assert_eq!(opts.qr_ttl_seconds, 2);
        assert!(!opts.relaxed_handshake_limit);
    }

    #[test]
    fn qr_ttl_defaults_to_120_seconds() {
        let args: Vec<String> = ["sidetab-engine"].iter().map(|s| s.to_string()).collect();
        assert_eq!(parse_options(&args).qr_ttl_seconds, 120);
    }

    #[test]
    fn closest_preset_maps_correctly() {
        assert_eq!(closest_preset(1.0), 1.0);
        assert_eq!(closest_preset(1.2), 1.25);
        assert_eq!(closest_preset(1.6), 1.5);
        assert_eq!(closest_preset(1.9), 2.0);
    }
}
