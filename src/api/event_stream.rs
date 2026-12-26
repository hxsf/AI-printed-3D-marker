//! The browser can send ordinary commands while this independent response
//! streams committed session events and replaceable model drafts. Reconnecting never issues a command.
use super::{Cursor, run};
use crate::store::{Error, Result, Store};
use axum::{
    body::Body,
    extract::{
        Path, Query, State,
        rejection::QueryRejection,
        ws::{Message, WebSocketUpgrade},
    },
    http::{HeaderMap, Uri, header},
    response::{IntoResponse, Response, Sse, sse::Event},
};
use futures_util::{Stream, StreamExt, stream};
use serde_json::{Value, json};
use std::{convert::Infallible, sync::Arc, time::Duration};
use tokio::{
    sync::watch,
    time::{Instant, sleep_until, timeout},
};

const PAGE: usize = 32;
const HEARTBEAT: Duration = Duration::from_secs(15);
const MAX_FRAME: usize = 32 * 1024;
type Position = std::result::Result<Query<Cursor>, QueryRejection>;

enum Frame {
    KeepAlive,
    Event(i64, String),
    Live(String),
}

// No per-client event queue: the journal owns the backlog. The watch channel
// coalesces bursts and only signals that another cursor read may be useful.
struct Feed {
    store: Arc<Store>,
    session: String,
    changes: watch::Receiver<Option<i64>>,
    live: crate::provider::live::Subscription,
    after: i64,
    page: std::vec::IntoIter<Value>,
    more: bool,
}

impl Feed {
    async fn refill(&mut self) -> Result<()> {
        let id = self.session.clone();
        let after = self.after;
        let events = run(self.store.clone(), move |store| {
            store.event_page(&id, after, PAGE)
        })
        .await?;
        self.more = events.len() == PAGE;
        self.page = events.into_iter();
        Ok(())
    }

    async fn next(mut self) -> Option<(Frame, Self)> {
        // Writes in other sessions wake the shared journal too. Do not let
        // unrelated traffic push this subscriber's heartbeat back forever.
        let deadline = Instant::now() + HEARTBEAT;
        loop {
            (*self.changes.borrow())?;
            if let Some(row) = self.page.next() {
                let id = row["id"].as_i64()?;
                self.after = id;
                let mut line = row.to_string();
                if line.len() > MAX_FRAME {
                    // Don't block lightweight progress on a large attachment.
                    // Consumers catch up by GET from their last applied cursor.
                    line = json!({"type":"refresh","session_id":self.session,"id":id}).to_string();
                }
                return Some((Frame::Event(id, line), self));
            }
            if !self.more {
                if Instant::now() >= deadline {
                    return Some((Frame::KeepAlive, self));
                }
                tokio::select! {
                    _ = sleep_until(deadline) => return Some((Frame::KeepAlive, self)),
                    result = self.changes.changed() => result.ok()?,
                    draft = self.live.changed() => return Some((Frame::Live(draft), self)),
                }
            }
            // Mark the wake *before* reading. A write concurrent with the read
            // remains visible to the next changed(), even if this page is empty.
            let latest = (*self.changes.borrow_and_update())?;
            if !self.more && latest <= self.after {
                continue;
            }
            self.refill().await.ok()?;
        }
    }
}

async fn subscribe(
    store: Arc<Store>,
    session: String,
    position: Position,
    last: Option<&str>,
) -> Result<impl Stream<Item = Frame> + Send + 'static> {
    let Query(cursor) = position.map_err(|e| Error::new(400, "bad_input", e.body_text()))?;
    if cursor.after < 0 {
        return Err(Error::invalid("after must be nonnegative"));
    }
    let reconnect = last
        .unwrap_or("0")
        .parse::<i64>()
        .ok()
        .filter(|n| *n >= 0)
        .ok_or_else(|| Error::invalid("Invalid Last-Event-ID"))?;
    let mut feed = Feed {
        changes: store.subscribe_events(),
        live: store.model_streams.subscribe(&session),
        store,
        session,
        after: cursor.after.max(reconnect),
        page: Vec::new().into_iter(),
        more: true,
    };
    // Check the session/position before upgrading or returning a 200.
    feed.refill().await?;
    Ok(stream::once(std::future::ready(Frame::KeepAlive)).chain(stream::unfold(feed, Feed::next)))
}

fn unbuffered(mut response: Response) -> Response {
    let h = response.headers_mut();
    h.insert(
        header::CACHE_CONTROL,
        "no-store, no-transform".parse().unwrap(),
    );
    h.insert("x-accel-buffering", "no".parse().unwrap());
    response
}

pub(super) async fn http(
    State(store): State<Arc<Store>>,
    Path(id): Path<String>,
    position: Position,
) -> Result<Response> {
    let records = subscribe(store, id, position, None).await?.map(|frame| {
        let mut line = match frame {
            Frame::Event(_, data) | Frame::Live(data) => data,
            Frame::KeepAlive => String::new(),
        };
        line.push('\n');
        Ok::<_, Infallible>(line)
    });
    Ok(unbuffered(
        (
            [(header::CONTENT_TYPE, "application/x-ndjson; charset=utf-8")],
            Body::from_stream(records),
        )
            .into_response(),
    ))
}

pub(super) async fn sse(
    State(store): State<Arc<Store>>,
    Path(id): Path<String>,
    headers: HeaderMap,
    position: Position,
) -> Result<Response> {
    let last = headers
        .get("last-event-id")
        .map(|v| v.to_str())
        .transpose()
        .map_err(|_| Error::invalid("Invalid Last-Event-ID"))?;
    let records = subscribe(store, id, position, last).await?.map(|frame| {
        Ok::<_, Infallible>(match frame {
            Frame::KeepAlive => Event::default().comment("keepalive"),
            Frame::Event(id, data) => Event::default().id(id.to_string()).data(data),
            Frame::Live(data) => Event::default().data(data),
        })
    });
    Ok(unbuffered(Sse::new(records).into_response()))
}

// WebSocket does not enforce browser CORS. Honor the original public Host,
// including the port. Ignore untrusted forwarded-host headers.
fn check_origin(headers: &HeaderMap, uri: &Uri) -> Result<()> {
    let denied = || Error::new(403, "origin_denied", "WebSocket requires the same origin");
    if let Some(origin) = headers.get(header::ORIGIN) {
        let origin = origin.to_str().map_err(|_| denied())?;
        let host = headers
            .get(header::HOST)
            .and_then(|v| v.to_str().ok())
            .or_else(|| uri.authority().map(|a| a.as_str()))
            .ok_or_else(denied)?;
        if !origin
            .strip_prefix("https://")
            .or_else(|| origin.strip_prefix("http://"))
            .is_some_and(|authority| authority.eq_ignore_ascii_case(host))
            || headers
                .get("sec-fetch-site")
                .is_some_and(|site| site != "same-origin" && site != "none")
        {
            return Err(denied());
        }
    }
    Ok(())
}

pub(super) async fn socket(
    State(store): State<Arc<Store>>,
    Path(id): Path<String>,
    headers: HeaderMap,
    uri: Uri,
    position: Position,
    upgrade: WebSocketUpgrade,
) -> Result<Response> {
    check_origin(&headers, &uri)?;
    let feed = subscribe(store, id, position, None).await?;
    Ok(upgrade
        .read_buffer_size(4096)
        .max_frame_size(1024)
        .max_message_size(1024)
        .on_upgrade(move |mut socket| async move {
            let mut feed = std::pin::pin!(feed);
            let mut awaiting_pong = false;
            loop {
                let frame = tokio::select! {
                    next = feed.next() => match next {
                        Some(Frame::Event(_, json) | Frame::Live(json)) => Message::Text(json.into()),
                        Some(Frame::KeepAlive) if !awaiting_pong => {
                            awaiting_pong = true;
                            Message::Ping(Default::default())
                        }
                        _ => break,
                    },
                    incoming = socket.recv() => match incoming {
                        Some(Ok(Message::Pong(_))) => { awaiting_pong = false; continue; }
                        Some(Ok(Message::Ping(_))) => continue,
                        // This transport is never an alternative write endpoint.
                        _ => break,
                    }
                };
                if !matches!(timeout(HEARTBEAT, socket.send(frame)).await, Ok(Ok(()))) {
                    break;
                }
            }
        }))
}
