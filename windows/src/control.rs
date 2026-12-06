use std::io::{self, BufRead, Write};
use std::sync::{mpsc, Arc, Mutex};
use std::thread;

use serde_json::Value;

use crate::slog;

#[derive(Debug, Clone, PartialEq)]
pub enum ControlCommand {
    Configure {
        scale: Option<f64>,
        fps: Option<u32>,
        bitrate_mbps: Option<f64>,
        position: Option<String>,
        prefer: Option<String>,
        idle_refresh: Option<bool>,
        lossless: Option<bool>,
        dynamic_resolution: Option<bool>,
    },
    Disconnect,
    Quit,
    Pair {
        id: String,
        accept: bool,
    },
    PairQr,
    CancelPairQr,
    Forget {
        id: String,
    },
    Rename {
        name: String,
    },
    Eof,
}

impl ControlCommand {
    pub fn parse(line: &str) -> Option<Self> {
        let value: Value = serde_json::from_str(line).ok()?;
        let obj = value.as_object()?;
        let cmd = obj.get("cmd")?.as_str()?;
        match cmd {
            "configure" => Some(Self::Configure {
                scale: obj.get("scale").and_then(Value::as_f64),
                fps: obj
                    .get("fps")
                    .and_then(Value::as_u64)
                    .and_then(|v| u32::try_from(v).ok()),
                bitrate_mbps: obj.get("bitrateMbps").and_then(Value::as_f64),
                position: obj
                    .get("position")
                    .and_then(Value::as_str)
                    .map(ToString::to_string),
                prefer: obj
                    .get("prefer")
                    .and_then(Value::as_str)
                    .map(ToString::to_string),
                idle_refresh: obj.get("idleRefresh").and_then(Value::as_bool),
                lossless: obj.get("lossless").and_then(Value::as_bool),
                dynamic_resolution: obj.get("dynamicResolution").and_then(Value::as_bool),
            }),
            "disconnect" => Some(Self::Disconnect),
            "quit" => Some(Self::Quit),
            "pairQR" => Some(Self::PairQr),
            "cancelPairQR" => Some(Self::CancelPairQr),
            "pair" => {
                let id = obj.get("id")?.as_str()?.to_string();
                let accept = obj.get("accept")?.as_bool()?;
                Some(Self::Pair { id, accept })
            }
            "forget" => {
                let id = obj.get("id")?.as_str()?.to_string();
                Some(Self::Forget { id })
            }
            "rename" => {
                let name = obj.get("name")?.as_str()?.trim().to_string();
                if name.is_empty() {
                    return None;
                }
                Some(Self::Rename { name })
            }
            _ => None,
        }
    }
}

#[derive(Clone)]
pub struct Emitter {
    control_stdio: bool,
    lock: Arc<Mutex<()>>,
    sink: Option<Arc<Mutex<mpsc::Sender<Value>>>>,
}

impl Emitter {
    pub fn new(control_stdio: bool) -> Self {
        Self {
            control_stdio,
            lock: Arc::new(Mutex::new(())),
            sink: None,
        }
    }

    /// An emitter that hands every event to a channel instead of stdout. Tests use it.
    pub fn channel() -> (Self, mpsc::Receiver<Value>) {
        let (tx, rx) = mpsc::channel();
        (
            Self {
                control_stdio: false,
                lock: Arc::new(Mutex::new(())),
                sink: Some(Arc::new(Mutex::new(tx))),
            },
            rx,
        )
    }

    pub fn emit(&self, event: Value) {
        let Ok(line) = serde_json::to_string(&event) else {
            return;
        };
        if let Some(sink) = &self.sink {
            let _ = sink.lock().unwrap_or_else(|e| e.into_inner()).send(event);
        }
        if self.control_stdio {
            let _guard = self.lock.lock().unwrap_or_else(|e| e.into_inner());
            let mut stdout = io::stdout().lock();
            let _ = writeln!(stdout, "{}", line);
            let _ = stdout.flush();
        } else if self.sink.is_none() {
            slog!("event {}", line);
        }
    }
}

pub fn spawn_stdin_reader<F>(on_command: F)
where
    F: Fn(ControlCommand) + Send + 'static,
{
    let _ = thread::Builder::new()
        .name("control-stdin".into())
        .spawn(move || {
            let stdin = io::stdin();
            for line in stdin.lock().lines() {
                let Ok(line) = line else {
                    break;
                };
                let trimmed = line.trim();
                if trimmed.is_empty() {
                    continue;
                }
                if let Some(cmd) = ControlCommand::parse(trimmed) {
                    on_command(cmd);
                } else {
                    slog!("control: ignoring unreadable line: {}", trimmed);
                }
            }
            on_command(ControlCommand::Eof);
        });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_v1_and_v2_commands() {
        assert_eq!(
            ControlCommand::parse(
                r#"{"cmd":"configure","scale":1.5,"fps":120,"bitrateMbps":40,"position":"left","prefer":"smoothness","idleRefresh":false,"lossless":true,"dynamicResolution":false}"#
            ),
            Some(ControlCommand::Configure {
                scale: Some(1.5),
                fps: Some(120),
                bitrate_mbps: Some(40.0),
                position: Some("left".into()),
                prefer: Some("smoothness".into()),
                idle_refresh: Some(false),
                lossless: Some(true),
                dynamic_resolution: Some(false),
            })
        );
        assert_eq!(
            ControlCommand::parse(r#"{"cmd":"pair","id":"abc","accept":true}"#),
            Some(ControlCommand::Pair {
                id: "abc".into(),
                accept: true,
            })
        );
        assert_eq!(
            ControlCommand::parse(r#"{"cmd":"forget","id":"abc"}"#),
            Some(ControlCommand::Forget { id: "abc".into() })
        );
        assert_eq!(
            ControlCommand::parse(r#"{"cmd":"rename","name":"Work PC"}"#),
            Some(ControlCommand::Rename {
                name: "Work PC".into(),
            })
        );
        assert_eq!(
            ControlCommand::parse(r#"{"cmd":"disconnect"}"#),
            Some(ControlCommand::Disconnect)
        );
        assert_eq!(
            ControlCommand::parse(r#"{"cmd":"quit"}"#),
            Some(ControlCommand::Quit)
        );
        assert_eq!(
            ControlCommand::parse(r#"{"cmd":"pairQR"}"#),
            Some(ControlCommand::PairQr)
        );
        assert_eq!(
            ControlCommand::parse(r#"{"cmd":"cancelPairQR"}"#),
            Some(ControlCommand::CancelPairQr)
        );
        assert_eq!(ControlCommand::parse(r#"{"cmd":"rename","name":"  "}"#), None);
    }

    #[test]
    fn channel_emitter_delivers_events() {
        let (emitter, rx) = Emitter::channel();
        emitter.emit(serde_json::json!({ "event": "ready", "port": 7999 }));
        let event = rx
            .recv_timeout(std::time::Duration::from_secs(1))
            .expect("event");
        assert_eq!(event["event"], "ready");
        assert_eq!(event["port"], 7999);
    }
}
