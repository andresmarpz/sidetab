use std::path::PathBuf;
use std::sync::atomic::AtomicBool;
use std::sync::Arc;

use sidetab_engine::cli::parse_options;
use sidetab_engine::control::{spawn_stdin_reader, Emitter};
use sidetab_engine::engine::{Engine, EngineConfig};
use sidetab_engine::slog;

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let options = parse_options(&args);

    #[cfg(windows)]
    {
        if let Some(ref wd) = options.watchdog {
            sidetab_engine::win::run_watchdog(wd);
            return;
        }
        sidetab_engine::win::init_process_dpi_awareness();
    }

    let host_name = options.host_name.clone().unwrap_or_else(default_host_name);
    let data_dir = options.data_dir.clone().unwrap_or_else(default_data_dir);

    let shutdown = Arc::new(AtomicBool::new(false));
    #[cfg(windows)]
    sidetab_engine::win::install_ctrl_handler(Arc::clone(&shutdown));

    let emitter = Emitter::new(options.control_stdio);

    #[cfg(windows)]
    let factory: Arc<dyn sidetab_engine::platform::PlatformFactory> =
        Arc::new(sidetab_engine::win::WindowsPlatformFactory {
            fake_source: options.fake_source,
        });

    #[cfg(not(windows))]
    let factory: Arc<dyn sidetab_engine::platform::PlatformFactory> =
        Arc::new(sidetab_engine::fake_source::HostFakePlatformFactory);

    let control_stdio = options.control_stdio;
    let config = EngineConfig {
        options,
        data_dir,
        host_name,
    };

    let (engine, ctrl_tx) = match Engine::new(config, factory, emitter.clone(), shutdown) {
        Ok(res) => res,
        Err(err) => {
            emitter.emit(serde_json::json!({ "event": "error", "message": err }));
            slog!("startup failed: {}", err);
            std::process::exit(1);
        }
    };

    if control_stdio {
        spawn_stdin_reader(move |cmd| {
            let _ = ctrl_tx.send(cmd);
        });
    }

    engine.run();
}

#[cfg(windows)]
fn default_host_name() -> String {
    sidetab_engine::win::default_host_name()
}

#[cfg(not(windows))]
fn default_host_name() -> String {
    std::env::var("HOSTNAME")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| "sidetab-host".to_string())
}

#[cfg(windows)]
fn default_data_dir() -> PathBuf {
    sidetab_engine::win::default_data_dir()
}

#[cfg(not(windows))]
fn default_data_dir() -> PathBuf {
    std::env::temp_dir().join("sidetab-windows-host-test")
}
