//! The channel background threads post to and the UI drains each frame.

use std::sync::Mutex;
use std::sync::mpsc::{Receiver, Sender, channel};

use rune::Waker;

use crate::state::Msg;

#[derive(Clone)]
pub struct Poster {
    tx: Sender<Msg>,
    waker: Waker,
}

impl Poster {
    pub fn post(&self, message: Msg) {
        if self.tx.send(message).is_ok() {
            (self.waker)();
        }
    }
}

pub struct Mailbox {
    rx: Mutex<Receiver<Msg>>,
}

impl Mailbox {
    pub fn open(waker: Waker) -> (Mailbox, Poster) {
        let (tx, rx) = channel();
        (Mailbox { rx: Mutex::new(rx) }, Poster { tx, waker })
    }

    pub fn drain(&self) -> Vec<Msg> {
        self.rx.lock().unwrap_or_else(|poisoned| poisoned.into_inner()).try_iter().collect()
    }
}
