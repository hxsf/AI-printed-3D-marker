//! The browser observes a *draft*, never a tool invocation. One coalescing
//! snapshot per active session; SQLite owns only completed model messages.
use super::{RESTART, Selection, Store};
use crate::store::{self, Error, Result};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    sync::{Arc, Mutex, Weak},
};
use tokio::{
    io::{AsyncBufReadExt, AsyncRead, AsyncReadExt, BufReader},
    sync::watch,
};

type Channel = watch::Sender<Option<Arc<Value>>>;

#[derive(Default)]
pub(crate) struct Streams(Mutex<HashMap<String, Weak<Channel>>>);

impl Streams {
    fn channel(&self, sid: &str) -> Arc<Channel> {
        let mut sessions = self.0.lock().unwrap();
        if let Some(existing) = sessions.get(sid).and_then(Weak::upgrade) {
            return existing;
        }
        sessions.retain(|_, c| c.strong_count() != 0);
        let channel = Arc::new(watch::channel(None).0);
        sessions.insert(sid.to_owned(), Arc::downgrade(&channel));
        channel
    }

    pub(crate) fn subscribe(&self, sid: &str) -> Subscription {
        let owner = self.channel(sid);
        let mut rx = owner.subscribe();
        rx.mark_changed(); // A tab opened mid-answer sees the latest prefix.
        Subscription { rx, _owner: owner }
    }
}

pub(crate) struct Subscription {
    rx: watch::Receiver<Option<Arc<Value>>>,
    _owner: Arc<Channel>,
}

impl Subscription {
    pub(crate) async fn changed(&mut self) -> String {
        loop {
            // _owner holds the sender for the entire life of the subscription.
            self.rx.changed().await.expect("live subscription owner");
            let snapshot = self.rx.borrow_and_update().clone();
            if let Some(snapshot) = snapshot {
                return snapshot.to_string();
            }
        }
    }
}

pub(super) struct Turn {
    channel: Arc<Channel>,
    identity: Value,
}

impl Turn {
    pub(super) fn begin(store: &Store, id: &str, revision: i64) -> Result<Self> {
        // Bind under the same lock as correction and stop. A late reader or
        // cancelled task cannot replace a newer attempt's draft.
        let db = store.connection()?;
        let row = store::fence(&db, id, revision, true)?;
        let sid = row["session_id"].as_str().ok_or_else(Error::missing)?;
        let channel = store.model_streams.channel(sid);
        let identity = json!({"type":"model_live","session_id":sid,
            "attempt_id":id,"input_revision":revision,"phase":"thinking"});
        channel.send_replace(Some(Arc::new(identity.clone())));
        Ok(Self { channel, identity })
    }

    fn publish(&self, phase: &str, text: &str, tool: Option<&str>) {
        let mut frame = self.identity.clone();
        frame["phase"] = json!(phase);
        if !text.is_empty() {
            frame["text"] = json!(text);
        }
        if let Some(tool) = tool {
            frame["tool"] = json!(tool);
        }
        self.channel.send_if_modified(|current| {
            if current.as_ref().is_none_or(|old| {
                old["attempt_id"] != self.identity["attempt_id"]
                    || old["input_revision"] != self.identity["input_revision"]
                    || **old == frame
            }) {
                return false;
            }
            *current = Some(Arc::new(frame));
            true
        });
    }

    pub(super) fn running(&self, tool: &str) {
        self.publish("running", "", Some(tool));
    }
}

impl Drop for Turn {
    fn drop(&mut self) {
        self.publish("clear", "", None);
    }
}

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
enum Change {
    Text {
        delta: String,
    },
    Tool {
        name: String,
    },
    Result {
        data: String,
        comment: Option<String>,
    },
}

pub(super) struct Output {
    pub raw: Vec<u8>,
    pub comment: Option<String>,
}

// Keep reading while the HTTPS subprocess is alive. A success frame without
// a successful process exit is never eligible for execution.
pub(super) async fn read(
    stdout: impl AsyncRead + Unpin,
    turn: &Turn,
    selection: &Selection,
) -> std::result::Result<Option<Output>, &'static str> {
    const MAX_PIPE: u64 = 512 * 1024;
    let mut bounded = stdout.take(MAX_PIPE + 1);
    let mut lines = BufReader::new(&mut bounded).lines();
    let mut text = String::new();
    let mut tool = None;
    let mut result = None;
    turn.publish("thinking", "", None);
    while let Some(line) = lines.next_line().await.map_err(|_| "network")? {
        if result.is_some() {
            return Err("format");
        }
        if !selection
            .config
            .lock()
            .unwrap()
            .as_ref()
            .is_some_and(|c| c.version == selection.version)
        {
            return Err(RESTART);
        }
        match serde_json::from_str::<Change>(&line).map_err(|_| "format")? {
            Change::Text { delta } if text.len() + delta.len() <= 4 * 4096 => text.push_str(&delta),
            Change::Tool { name }
                if tool.is_none()
                    && !name.is_empty()
                    && name.len() <= 64
                    && name.bytes().all(|b| b.is_ascii_lowercase() || b == b'_') =>
            {
                tool = Some(name)
            }
            Change::Result { data, comment } => {
                result = Some(Output {
                    raw: data.into_bytes(),
                    comment,
                });
                continue;
            }
            _ => return Err("format"),
        }
        turn.publish(
            if tool.is_some() { "preparing" } else { "text" },
            &text,
            tool.as_deref(),
        );
    }
    if bounded.limit() == 0 {
        return Err("format");
    }
    Ok(result)
}
