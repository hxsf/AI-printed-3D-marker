//! The browser observes a *draft*, never a tool invocation. One coalescing
//! snapshot per active session; SQLite owns only completed model messages.
use super::Store;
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

    pub(super) fn publish(&self, phase: &str, text: &str, tool: Option<&str>) {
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
}

impl Drop for Turn {
    fn drop(&mut self) {
        self.publish("clear", "", None);
    }
}

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
enum Change {
    Activity,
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
    mut emit: impl FnMut(&str, &str, Option<&str>) -> std::result::Result<(), &'static str>,
) -> std::result::Result<Option<Output>, &'static str> {
    const MAX_FRAME: u64 = 1024 * 1024;
    let mut input = BufReader::new(stdout);
    let mut line = Vec::new();
    let mut text = String::new();
    let mut tool = None;
    let mut result = None;
    emit("thinking", "", None)?;
    loop {
        line.clear();
        let read = tokio::time::timeout(
            std::time::Duration::from_secs(150),
            (&mut input)
                .take(MAX_FRAME + 1)
                .read_until(b'\n', &mut line),
        )
        .await
        .map_err(|_| "timeout")?
        .map_err(|_| "network")?;
        if read == 0 {
            return Ok(result);
        }
        if result.is_some() || read as u64 > MAX_FRAME || line.last() != Some(&b'\n') {
            return Err("format");
        }
        match serde_json::from_slice::<Change>(&line).map_err(|_| "format")? {
            // Forward liveness without exposing hidden tokens or tool arguments.
            Change::Activity => {}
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
        emit(
            if tool.is_some() {
                "preparing"
            } else if text.is_empty() {
                "thinking"
            } else {
                "text"
            },
            &text,
            tool.as_deref(),
        )?;
    }
}
