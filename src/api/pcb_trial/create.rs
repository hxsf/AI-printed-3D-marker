//! Explicit, trusted-local creation of a centered PartDesign pocket.
//! The provider proposes a decision. Only independently bound user evidence
//! supplies dimensions to the private host.
use super::{
    Host, Selection, agent, bridge, import, projects, rect::Binding, run, selected, stale,
    unavailable,
};
use crate::{
    message_source::SourceContext,
    snapshot::hash,
    store::{Result, Store},
};
use serde::{Deserialize, Deserializer, Serialize, de::Error as _};
use serde_json::{Value, json, value::RawValue};
use std::sync::Arc;
use uuid::Uuid;

mod evidence;
mod ledger;
#[cfg(test)]
mod tests;

use evidence::Inquiry;
pub(super) use ledger::eligible;

pub(crate) use crate::rect_pocket::CREATE_KIND as KIND;

// The dedicated project starts from text alone. Keep its other upload paths
// closed too, without changing read access, other projects or the file mode.
pub(in crate::api) fn restrict_uploads(host: &Host, routes: axum::Router) -> axum::Router {
    use axum::{
        Extension, RequestExt,
        extract::{Path, Request},
        http::Method,
        middleware::{self, Next},
        response::Response,
    };
    async fn guard(
        Extension(host): Extension<Arc<Host>>,
        mut request: Request,
        next: Next,
    ) -> Result<Response> {
        if request.method() == Method::PUT {
            let Path(ids) = request
                .extract_parts::<Path<std::collections::HashMap<String, String>>>()
                .await
                .map_err(|_| stale())?;
            if ids.get("pid") == Some(&host.project_id)
                || matches!(&host.mode, super::Mode::Responses(sid) if ids.get("sid") == Some(sid))
            {
                return Err(crate::store::Error::new(
                    409,
                    "pocket_create_text_only",
                    "当前建模会话只接收文字尺寸，不能上传文件。",
                ));
            }
        }
        Ok(next.run(request).await)
    }
    if host.create {
        routes.route_layer(middleware::from_fn(guard))
    } else {
        routes
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Target {
    project_id: String,
    #[serde(
        default,
        skip_serializing_if = "Option::is_none",
        deserialize_with = "reply"
    )]
    reply_to: Option<String>,
}

impl Target {
    // Replays do not depend on a live host, a credential or the current head.
    // They still have to be the exact blank-context turn that was submitted.
    pub(crate) fn verify_record(&self, record: &Value, text: &str) -> Result<()> {
        let dispatch = &record["source_dispatch"];
        if record["text"] != text
            || record["source_context"] != json!(blank_context())
            || record["attachments"] != json!([])
            || record.get("files").is_some()
            || record.get("pcb_trial").is_some()
            || dispatch["status"] != "pocket_create"
            || !matches!(dispatch["action"].as_str(), Some("ask" | "ready"))
            || !dispatch["request_id"].as_str().is_some_and(canonical)
            || dispatch["project_id"] != self.project_id
            || dispatch.get("reply_to") != Some(&json!(self.reply_to))
        {
            return Err(stale());
        }
        Ok(())
    }
}

fn canonical(id: &str) -> bool {
    Uuid::parse_str(id).is_ok_and(|v| v.to_string() == id)
}

fn reply<'de, D: Deserializer<'de>>(d: D) -> std::result::Result<Option<String>, D::Error> {
    String::deserialize(d).map(Some)
}

// Absence preserves the existing Send protocol. Explicit null, positional
// encodings and extra request fields must not fall through to normal chat.
pub(crate) fn target<'de, D: Deserializer<'de>>(
    d: D,
) -> std::result::Result<Option<Target>, D::Error> {
    let raw = Box::<RawValue>::deserialize(d)?;
    if !raw.get().starts_with('{') {
        return Err(D::Error::custom("Expected a pocket creation target"));
    }
    let target: Target = serde_json::from_str(raw.get()).map_err(D::Error::custom)?;
    if !canonical(&target.project_id) || target.reply_to.as_deref().is_some_and(|id| !canonical(id))
    {
        return Err(D::Error::custom(
            "Expected canonical project and question identifiers",
        ));
    }
    Ok(Some(target))
}

pub(crate) fn blank_context() -> SourceContext {
    SourceContext {
        base_preview_id: None,
        source_commit_id: None,
        expected_input_revision: 0,
        clarification_of: None,
        correction_of: None,
    }
}

pub(crate) struct Turn {
    pub sid: String,
    pub submission: String,
    pub text: String,
    pub target: Target,
    pub digest: String,
}

struct Work {
    turn: Turn,
    request: String,
    inquiry: Inquiry,
    call: selected::Call,
}

impl Work {
    async fn decide(&self) -> std::result::Result<Option<Binding>, &'static str> {
        let raw = self
            .call
            .propose(&self.inquiry.payload(&self.turn.text))
            .await;
        let result = raw.and_then(|bytes| {
            self.inquiry.validate(&bytes).map_err(|e| match e.code {
                "unsupported_selected_request" => "unsupported",
                _ => "invalid",
            })
        });
        self.call.decision(match &result {
            Ok(None) => "ask",
            Ok(Some(_)) => "create",
            Err(reason) => reason,
        });
        result
    }

    async fn build(
        self: &Arc<Self>,
        store: Arc<Store>,
        host: &Arc<Host>,
        binding: Binding,
    ) -> Result<Value> {
        let channel = host.bridge.as_ref().ok_or_else(unavailable)?;
        let _registration = channel
            .registration
            .clone()
            .try_acquire_owned()
            .map_err(|_| stale())?;
        let ticket = import::Ticket {
            project: self.turn.target.project_id.clone(),
            sid: self.turn.sid.clone(),
            request: self.request.clone(),
            submission: self.turn.submission.clone(),
            digest: binding.input_sha256.clone(),
        };
        let raw = serde_json::to_vec(&json!({
            "kind": KIND, "project_id": ticket.project, "session_id": ticket.sid,
            "request_id": ticket.request, "dims100": binding.dims100, "input_sha256": ticket.digest,
        }))?;
        let wire = hash(&raw);
        let (work, h, t) = (self.clone(), host.clone(), ticket.clone());
        let dispatched = run(store.clone(), move |s| work.enqueue(s, &h, &t, raw)).await;
        // Once a pending ticket is durable there is no second handoff.
        let received = match dispatched {
            Ok(recv) => recv.await,
            Err(e) => {
                if e.code == "selected_import_uncertain" {
                    channel.disable();
                }
                return Err(e);
            }
        };
        let (work, h) = (self.clone(), host.clone());
        let result = run(store, move |s| {
            let reply = received.map_err(|_| import::uncertain())?;
            let root = ticket.verify(s, &wire, &reply, Some(&binding))?;
            work.finish(s, &h, &ticket, root)
        })
        .await;
        result.map_err(|_| {
            // The producer may now hold a document that the API did not
            // register. A fresh submission cannot reuse this channel.
            channel.disable();
            import::uncertain()
        })
    }
}

pub(crate) async fn send(
    store: Arc<Store>,
    host: &Arc<Host>,
    selection: Selection,
    turn: Turn,
) -> Result<(bool, Value)> {
    if !host.create {
        return Err(agent::disabled());
    }
    if !canonical(&turn.submission)
        || host.project_id != turn.target.project_id
        || host.registering()
    {
        return Err(stale());
    }
    let channel = host.bridge.as_ref().ok_or_else(unavailable)?;
    if channel.loaded.get().is_some() {
        return Err(stale());
    }
    channel.probe().await?;
    let work = Arc::new(run(store.clone(), move |s| Work::reserve(s, turn, selection)).await?);
    let result = match work.decide().await {
        Err(reason) => return run(store, move |s| Err(work.call.fail(s, reason)?)).await,
        Ok(None) => {
            let (w, h) = (work.clone(), host.clone());
            run(store.clone(), move |s| w.ask(s, &h)).await
        }
        Ok(Some(binding)) => work.build(store.clone(), host, binding).await,
    };
    match result {
        Ok(receipt) => Ok((true, receipt)),
        Err(error) => run(store, move |s| Err(work.call.admission_failed(s, error)?)).await,
    }
}
