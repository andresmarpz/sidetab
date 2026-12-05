use std::io::{self, BufRead, Write};
use std::sync::{Arc, Mutex};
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
    },
    Disconnect,
    Quit,
    Pair {
        id: String,
        accept: bool,
    },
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
            }),
            "disconnect" => Some(Self::Disconnect),
            "quit" => Some(Self::Quit),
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
}

impl Emitter {
    pub fn new(control_stdio: bool) -> Self {
        Self {
            control_stdio,
            lock: Arc::new(Mutex::new(())),
        }
    }

    pub fn emit(&self, event: Value) {
        let Ok(line) = serde_json::to_string(&event) else {
            return;
        };
        if self.control_stdio {
            let _guard = self.lock.lock().unwrap_or_else(|e| e.into_inner());
            let mut stdout = io::stdout().lock();
            let _ = writeln!(stdout, "{}", line);
            let _ = stdout.flush();
        } else {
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
                r#"{"cmd":"configure","scale":1.5,"fps":120,"bitrateMbps":40,"position":"left","prefer":"smoothness","idleRefresh":false,"lossless":true}"#
            ),
            Some(ControlCommand::Configure {
                scale: Some(1.5),
                fps: Some(120),
                bitrate_mbps: Some(40.0),
                position: Some("left".into()),
                prefer: Some("smoothness".into()),
                idle_refresh: Some(false),
                lossless: Some(true),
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
        assert_eq!(ControlCommand::parse(r#"{"cmd":"rename","name":"  "}"#), None);
    }
}
