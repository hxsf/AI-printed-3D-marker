//! Project-bound fixture trials. Only a live local producer can receive work.
//! Historical review and private selection use registered SQLite records.
use super::{no_store, pcb_inspect, run};
use crate::{
    cad_review::CadWorker,
    conversation::{saved_attachment, submission_conflict},
    message_source::SourceContext,
    projects,
    provider::{Provider, Selection, selected},
    store::{Error, Result, Store, parse},
};
use axum::{
    Extension, Json, Router,
    extract::{Path, State},
    middleware,
    routing::{get, post},
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::sync::{
    Arc,
    atomic::{AtomicBool, Ordering},
};
use tokio::sync::Mutex;
use uuid::Uuid;

fn r1(inspection: &Value) -> bool {
    inspection["cad_identity"]["model_uid"] == "public-review-fixture-r1"
        && inspection["driver"]["name"] == "Left.Height"
}

fn pocket(inspection: &Value) -> bool {
    (rect::dynamic(inspection)
        || inspection["cad_identity"]["model_uid"] == "public-freecad-partdesign")
        && inspection["driver"]["name"] == "Pocket.Length"
}

pub(crate) mod agent;
mod bridge;
mod continuation;
pub(crate) mod create;
mod history;
pub(super) mod import;
mod intent;
mod lineage;
mod native;
pub(super) use crate::rect_pocket as rect;
use intent::Intent;
use lineage::Edge;
pub(crate) use lineage::{Submission, decorate_receipt};

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Target {
    project_id: String,
    manifest_sha256: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) reply_to: Option<String>,
}

enum Mode {
    Local,
    Replay,
    Responses(String),
    Disabled,
}

impl Mode {
    fn configured(store: &Store, project: &str, provider: &Provider) -> Option<Self> {
        let mode = std::env::var("MARKER_SELECTED_AGENT_MODE");
        if !provider.selected_only {
            return Some(if mode.as_deref() == Ok("replay-v1") {
                Self::Replay
            } else {
                Self::Local
            });
        }
        if mode.as_deref() != Ok(selected::MODE) || !provider.trial_enabled() {
            return Some(Self::Disabled);
        }
        let Ok(sid) = std::env::var("MARKER_SELECTED_AGENT_SESSION_ID") else {
            return Some(Self::Disabled);
        };
        if !Uuid::parse_str(&sid).is_ok_and(|id| id.to_string() == sid) {
            return Some(Self::Disabled);
        }
        let member: bool = store.connection().ok()?.query_row(
            "SELECT EXISTS(SELECT 1 FROM project_sessions WHERE project_id=?1 AND session_id=?2)",
            params![project, sid],
            |row| row.get(0),
        ).ok()?;
        Some(if member {
            Self::Responses(sid)
        } else {
            Self::Disabled
        })
    }
}

struct Flight {
    digest: String,
    done: tokio::sync::watch::Receiver<()>,
}

type Flights = std::collections::HashMap<(String, String), Flight>;

// Keep the original serialization of offline trials. Responses admission
// instead holds only a sender: unrelated messages and settings can proceed.
pub(crate) struct Admission<'a> {
    _offline: Option<tokio::sync::MutexGuard<'a, Flights>>,
    _leader: Option<tokio::sync::watch::Sender<()>>,
}

pub(crate) struct Host {
    project_id: String,
    admission: Mutex<Flights>,
    bridge: Option<bridge::Channel>,
    mode: Mode,
    import: bool,
    create: bool,
    continuation: Option<continuation::Mode>,
}

pub(crate) fn stale() -> Error {
    Error::new(
        409,
        "stale_selection",
        "选区或追问已过期，请重新选择当前原版对应的面。",
    )
}

pub(crate) fn unavailable() -> Error {
    Error::new(409, "pcb_trial_unavailable", "本机未绑定此项目的试算宿主。")
}

fn current(
    store: &Store,
    conn: &Connection,
    project: &str,
    sid: &str,
    context: &Value,
    manifest: &str,
) -> Result<()> {
    current_root(conn, project, sid, context, manifest)?;
    // Includes writers in other sessions and unsettled single-Worker jobs.
    projects::admit_writer(store, conn, sid, false)
}

fn current_root(
    conn: &Connection,
    project: &str,
    sid: &str,
    context: &Value,
    manifest: &str,
) -> Result<()> {
    let valid: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM project_sessions m
         JOIN sessions s ON s.id=m.session_id
         JOIN previews p ON p.id=s.current_preview_id AND p.session_id=s.id
         JOIN preview_snapshots a ON a.preview_id=p.id
         JOIN preview_source_commits g ON g.preview_id=p.id
         WHERE m.project_id=?1 AND m.session_id=?2 AND s.state='idle'
         AND p.id=?3 AND g.commit_id=?4 AND s.input_revision=?5 AND a.manifest_sha256=?6
         AND p.base_preview_id IS NULL)",
        params![
            project,
            sid,
            context["base_preview_id"].as_str(),
            context["source_commit_id"].as_str(),
            context["expected_input_revision"].as_i64(),
            manifest
        ],
        |r| r.get(0),
    )?;
    if !valid {
        return Err(stale());
    }
    Ok(())
}

struct Trial {
    sid: String,
    id: i64,
    root: i64,
    reply_to: Option<String>,
    inspection: Value,
    intent: Intent,
    status: String,
    result: Option<Value>,
    continuation: Option<continuation::Parent>,
}

fn load(conn: &Connection, project: &str, request: &str) -> Result<Trial> {
    let mut trial = load_base(conn, project, request)?;
    if rect::dynamic(&trial.inspection) {
        trial.continuation = continuation::retained(conn, project, request, &trial)?;
    }
    Ok(trial)
}

fn load_base(conn: &Connection, project: &str, request: &str) -> Result<Trial> {
    let (sid, id, root, reply_to, inspection, intent, status, result) = conn
        .query_row(
            "SELECT session_id,message_id,root_message_id,reply_to,inspection,intent,status,result
         FROM pcb_trials WHERE project_id=?1 AND request_id=?2",
            params![project, request],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get(1)?,
                    r.get(2)?,
                    r.get(3)?,
                    parse(r.get(4)?)?,
                    r.get::<_, String>(5)?,
                    r.get(6)?,
                    r.get::<_, Option<String>>(7)?.map(parse).transpose()?,
                ))
            },
        )
        .optional()?
        .ok_or_else(Error::missing)?;
    import::verify_pick(conn, &sid, &inspection)?;
    let intent = serde_json::from_str(&intent).map_err(|err| {
        if rect::dynamic(&inspection) {
            // A malformed saved question cannot authorize any descendant.
            stale()
        } else {
            err.into()
        }
    })?;
    Ok(Trial {
        sid,
        id,
        root,
        reply_to,
        inspection,
        intent,
        status,
        result,
        continuation: None,
    })
}

fn latest(conn: &Connection, sid: &str, id: i64) -> Result<bool> {
    Ok(conn.query_row(
        "SELECT NOT EXISTS(SELECT 1 FROM pcb_trials WHERE session_id=?1 AND message_id>?2)",
        params![sid, id],
        |r| r.get(0),
    )?)
}

fn adjacent(conn: &Connection, sid: &str, id: i64, before: Option<i64>) -> Result<bool> {
    Ok(conn.query_row(
        "SELECT NOT EXISTS(SELECT 1 FROM conversation_messages WHERE session_id=?1 AND id>?2
         AND (?3 IS NULL OR id<?3))",
        params![sid, id, before],
        |r| r.get(0),
    )?)
}

fn parent(
    conn: &Connection,
    sid: &str,
    target: &Target,
    context: &Value,
    before: Option<i64>,
) -> Result<Option<Trial>> {
    let Some(request) = &target.reply_to else {
        return Ok(None);
    };
    let trial = load(conn, &target.project_id, request)
        .map_err(|e| if e.status == 404 { stale() } else { e })?;
    if trial.sid != sid
        || trial.inspection["source_context"] != *context
        || trial.inspection["manifest_sha256"] != target.manifest_sha256
        || !latest(conn, sid, trial.id)?
        || (trial.status == "awaiting_input" && !adjacent(conn, sid, trial.id, before)?)
        || trial
            .result
            .as_ref()
            .is_some_and(|r| r["reason"] == "stale_selection")
    {
        return Err(stale());
    }
    Ok(Some(trial))
}

pub(crate) struct Prepared {
    inspection: Value,
    online: Arc<AtomicBool>,
    pub(crate) request: String,
    proposal: Option<agent::Proposal>,
}

pub(crate) struct Turn<'a> {
    pub submission: &'a Submission,
    pub context: &'a SourceContext,
    pub selected: Option<&'a Value>,
    pub text: &'a str,
    pub id: &'a str,
}

impl Host {
    // Only installed on the feature-enabled local single-worker router. The
    // project comes from trusted startup configuration, never the request.
    pub(super) fn configured(store: Arc<Store>, provider: &Provider) -> Option<Self> {
        let project_id = std::env::var("MARKER_PCB_TRIAL_PROJECT_ID").ok()?;
        if Uuid::parse_str(&project_id).ok()?.to_string() != project_id {
            return None;
        }
        let mut mode = Mode::configured(&store, &project_id, provider)?;
        let configured = std::env::var_os("MARKER_SELECTED_IMPORT");
        let mut import = matches!(mode, Mode::Responses(_))
            && configured.as_deref() == Some(std::ffi::OsStr::new(rect::KIND));
        if configured.is_some() && !import {
            mode = Mode::Disabled;
        }
        let transport = std::env::var("MARKER_PCB_TRIAL_TRANSPORT");
        let continuation = if transport.as_deref() == Ok("socketpair-v1") {
            match std::env::var_os("MARKER_SELECTED_POCKET_CONTINUATION").as_deref() {
                None => None,
                Some(v) if import && v == "live-v1" => Some(continuation::Mode::Live),
                Some(v) if import && v == "resume-v1" => Some(continuation::Mode::Resume),
                Some(_) => {
                    mode = Mode::Disabled;
                    import = false;
                    None
                }
            }
        } else {
            None
        };
        let create = match std::env::var_os("MARKER_SELECTED_POCKET_CREATE").as_deref() {
            None => false,
            Some(v)
                if v == create::KIND
                    && import
                    && continuation == Some(continuation::Mode::Live) =>
            {
                true
            }
            Some(_) => {
                // A misspelled or incomplete dedicated startup cannot opt
                // into the file importer or the ordinary model instead.
                mode = Mode::Disabled;
                import = false;
                false
            }
        };
        // The API binary already requires 127.0.0.1 and --single-worker for
        // this project binding. An invalid socket never enables history mode.
        let bridge = match transport.as_deref() {
            Ok("socketpair-v1") => Some(
                bridge::Channel::start(store, project_id.clone(), import, continuation.is_some())
                    .ok()?,
            ),
            Ok("history-v1") => None,
            _ => return None,
        };
        Some(Self {
            bridge,
            continuation,
            project_id,
            mode,
            import,
            create,
            admission: Mutex::default(),
        })
    }

    pub(crate) fn available(&self) -> bool {
        self.bridge.as_ref().is_some_and(bridge::Channel::available)
    }

    pub(crate) fn wake(&self) {
        if let Some(bridge) = &self.bridge {
            bridge.wake();
        }
    }

    // A channel coalesces equivalent concurrent Responses sends.
    // The sender is owned by the detached admission task and closes on drop.
    // Only the durable reservation decides whether a cold retry may proceed.
    pub(crate) async fn enter(
        &self,
        sid: &str,
        id: &str,
        digest: &str,
    ) -> Result<Option<Admission<'_>>> {
        let mut calls = self.admission.lock().await;
        if !matches!(self.mode, Mode::Responses(_)) {
            return Ok(Some(Admission {
                _offline: Some(calls),
                _leader: None,
            }));
        }
        calls.retain(|_, f| f.done.has_changed().is_ok());
        let key = (sid.to_owned(), id.to_owned());
        if let Some(active) = calls.get(&key) {
            if active.digest != digest {
                return Err(submission_conflict());
            }
            let mut follow = active.done.clone();
            drop(calls);
            let _ = follow.changed().await;
            return Ok(None);
        }
        let (leader, done) = tokio::sync::watch::channel(());
        calls.insert(
            key,
            Flight {
                digest: digest.into(),
                done,
            },
        );
        Ok(Some(Admission {
            _offline: None,
            _leader: Some(leader),
        }))
    }

    pub(crate) fn authorize(
        &self,
        sid: &str,
        provider: Option<&Provider>,
        headers: &axum::http::HeaderMap,
    ) -> Result<Option<Selection>> {
        if self.continuation.is_some() && !import::same_origin(headers) {
            return Err(Error::new(
                403,
                "provider_locked",
                "仅允许从当前本机工作台发送。",
            ));
        }
        match &self.mode {
            Mode::Responses(expected) if expected == sid && self.available() => provider
                .ok_or_else(agent::disabled)?
                .for_trial(headers)
                .map(Some),
            Mode::Responses(_) | Mode::Disabled => Err(agent::disabled()),
            _ if headers.contains_key("x-selected-agent") => Err(agent::disabled()),
            _ => Ok(None),
        }
    }

    pub(crate) fn replay(&self, submission: &str, record: &Value) {
        if let Some(id) = record["pcb_trial"]["request_id"]
            .as_str()
            .or_else(|| record["source_dispatch"]["request_id"].as_str())
        {
            match self.mode {
                Mode::Replay => agent::trace(submission, id, "replay", "returned", 1),
                Mode::Responses(_) => selected::trace(submission, id, "replay", "returned"),
                _ => (),
            }
        }
    }

    pub(super) fn registering(&self) -> bool {
        self.import
            && self
                .bridge
                .as_ref()
                .is_some_and(|b| b.registration.available_permits() == 0)
    }

    // No socket is possible only for an explicit history-v1 startup.
    fn native_scope(&self, sid: &str) -> bool {
        self.import
            && matches!(&self.mode,Mode::Responses(expected) if expected == sid)
            && (self.bridge.is_none() || self.available())
    }

    pub(super) fn capability(
        &self,
        conn: &Connection,
        sid: &str,
        mut session: Value,
        preparing: bool,
    ) -> Result<Value> {
        if conn.query_row(
            "SELECT EXISTS(SELECT 1 FROM project_sessions WHERE project_id=?1 AND session_id=?2)",
            params![self.project_id, sid],
            |r| r.get::<_, bool>(0),
        )? {
            session["pcb_trial_history_available"] = json!(true);
            // import::decorate reconstructed this root from the registered
            // preview, frozen Git commit and manifest in this transaction.
            let root = &session["selected_root"];
            if self.native_scope(sid)
                && root["kind"] == rect::KIND
                && root["preview_id"] == session["current_preview_id"]
                && root["input_revision"] == session["input_revision"]
                && session["state"] == "idle"
                && native::frozen_parent(conn, sid).is_ok()
            {
                session["selected_native_available"] = json!(true);
            }
            if self.available() {
                let root = &session["selected_root"];
                if self.import {
                    if !matches!(&self.mode,Mode::Responses(expected) if expected==sid) {
                        return Ok(session);
                    }
                    if self.continuation == Some(continuation::Mode::Resume) {
                        if session["selected_native_available"] == true {
                            session["selected_pocket_continuation"] = json!("resume-v1");
                            session["selected_agent_mode"] = json!(selected::MODE);
                            session["pcb_trial_available"] = json!(true);
                        }
                        return Ok(session);
                    }
                    // A live registration occupies the file slot. Preserve the scoped
                    // settings and launcher heartbeat, never authorize a second upload.
                    // The permit can change on either side of this read transaction.
                    let live_import = preparing || self.registering();
                    if root.is_null() {
                        if self.create {
                            if !create::eligible(conn, &self.project_id, sid)? {
                                return Ok(session);
                            }
                            if !live_import && !import::occupied(conn, sid)? {
                                session["selected_create_available"] = json!(true);
                            } else if !live_import {
                                return Ok(session);
                            }
                        } else if import::available(conn, &self.project_id, sid)? {
                            session["selected_import_available"] = json!(true);
                        } else if !live_import || !import::empty(conn, &self.project_id, sid)? {
                            return Ok(session);
                        }
                    } else if !self.owns_root(root["preview_id"].as_str())
                        || root["preview_id"] != session["current_preview_id"]
                        || root["input_revision"] != session["input_revision"]
                        || session["state"] != "idle"
                    {
                        return Ok(session);
                    }
                    if self.continuation == Some(continuation::Mode::Live)
                        && session["selected_native_available"] == true
                    {
                        session["selected_pocket_continuation"] = json!("live-v1");
                    }
                } else if !root.is_null() {
                    return Ok(session);
                }
                match &self.mode {
                    Mode::Responses(expected) if expected == sid => {
                        session["selected_agent_mode"] = json!(selected::MODE);
                        session["pcb_trial_available"] = json!(true);
                    }
                    Mode::Local | Mode::Replay => session["pcb_trial_available"] = json!(true),
                    _ => (),
                }
            }
        }
        Ok(session)
    }

    fn owns_root(&self, pid: Option<&str>) -> bool {
        self.import
            && pid.is_some()
            && self
                .bridge
                .as_ref()
                .and_then(|b| b.loaded.get())
                .map(String::as_str)
                == pid
    }

    pub(crate) async fn prepare(
        &self,
        store: Arc<Store>,
        worker: &CadWorker,
        sid: &str,
        turn: Turn<'_>,
        selection: Option<&Selection>,
    ) -> Result<Prepared> {
        let bridge = self
            .bridge
            .as_ref()
            .filter(|b| b.available())
            .ok_or_else(unavailable)?;
        let target = &turn.submission.target;
        let generation = selection.map(Selection::generation);
        let continuing = selection.is_some() && turn.submission.origin.is_some();
        let resume = self.continuation == Some(continuation::Mode::Resume);
        if target.project_id != self.project_id
            || (continuing && self.continuation.is_none())
            || (resume && !continuing)
        {
            return Err(stale());
        }
        if self.import && !resume && !self.owns_root(turn.context.base_preview_id.as_deref()) {
            return Err(stale());
        }
        let context = serde_json::to_value(turn.context)?;
        let (attachment, original, prior) = {
            let (sid, submission, context, selected) = (
                sid.to_owned(),
                turn.submission.clone(),
                context.clone(),
                turn.selected.cloned(),
            );
            let text = turn.text.to_owned();
            run(store.clone(), move |s| {
                let mut connection = s.connection()?;
                let conn = connection.transaction()?;
                let target = &submission.target;
                current(
                    s,
                    &conn,
                    &target.project_id,
                    &sid,
                    &context,
                    &target.manifest_sha256,
                )?;
                let binding = submission.resolve(&conn, &sid, &context, None)?;
                if continuing != binding.continuation.is_some() {
                    return Err(stale());
                }
                if let Some(parent) = &binding.continuation {
                    parent.step(&text, binding.prior.is_some())?;
                }
                selected::check_question(
                    &conn,
                    &sid,
                    target.reply_to.as_deref(),
                    generation.as_deref(),
                )?;
                match (binding.inspection(), selected) {
                    (Some(original), None) => {
                        let root = original["message_id"].as_i64().ok_or_else(stale)?;
                        let aid = original["attachment_id"].as_str().ok_or_else(stale)?;
                        Ok((
                            saved_attachment(&conn, &sid, root, aid)?,
                            Some(original.clone()),
                            binding.prior,
                        ))
                    }
                    (None, Some(a)) => Ok((a, None, None)),
                    _ => Err(stale()),
                }
            })
            .await?
        };
        // No connection guard survives the await. Both new selections and
        // inherited answers use the same real projection as POST pcb-inspect.
        let request = Uuid::new_v4().to_string();
        if continuing {
            // P was reviewed against the original stored pick above. Reproject
            // that attachment only after a valid, exact, one-step proposal.
            let inspection = original.filter(rect::dynamic).ok_or_else(stale)?;
            bridge.probe().await?;
            return Ok(Prepared {
                inspection,
                online: bridge.alive.clone(),
                request,
                proposal: None,
            });
        }
        let projected = pcb_inspect::project_message(
            store,
            worker,
            sid.into(),
            attachment,
            context,
            target.manifest_sha256.clone(),
        )
        .await;
        let outcome = projected.as_ref().map_or_else(|e| e.code, |_| "projected");
        match self.mode {
            Mode::Replay => agent::trace(turn.id, &request, "inspect", outcome, 1),
            Mode::Responses(_) => selected::trace(turn.id, &request, "inspect", outcome),
            _ => (),
        }
        let mut inspection = projected?;
        if rect::dynamic(&inspection) {
            if !self.import || selection.is_none() {
                return Err(stale());
            }
            bridge.probe().await?;
        }
        if let Some(prior) = original {
            inspection["message_id"] = prior["message_id"].clone();
            if inspection != prior {
                return Err(stale());
            }
        }
        // No SQL guard is held while obtaining a proposal. Revalidate the
        // same root, question and decision before publishing the message.
        let proposal = if selection.is_some() {
            if !pocket(&inspection) && !r1(&inspection) {
                return Err(agent::unsupported());
            }
            // Reserve against a fresh SQL binding before any external call.
            None
        } else if pocket(&inspection) || (r1(&inspection) && matches!(self.mode, Mode::Replay)) {
            if !matches!(self.mode, Mode::Replay) {
                return Err(agent::disabled());
            }
            if turn.submission.origin.is_some() {
                return Err(stale());
            }
            let scope = agent::Scope::bind(&target.project_id, turn.id, prior.as_ref())?;
            Some(agent::decide(scope, &inspection, &turn, &request)?)
        } else {
            None
        };
        Ok(Prepared {
            inspection,
            online: bridge.alive.clone(),
            request,
            proposal,
        })
    }
}

impl Prepared {
    pub(crate) fn reserve(
        &self,
        store: &Store,
        sid: &str,
        target: &Submission,
        text: &str,
        call: &selected::Call,
    ) -> Result<agent::Inquiry> {
        if !self.online.load(Ordering::Acquire) {
            return Err(unavailable());
        }
        let mut conn = store.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let context = &self.inspection["source_context"];
        current(
            store,
            &tx,
            &target.target.project_id,
            sid,
            context,
            &target.target.manifest_sha256,
        )?;
        let binding = target.resolve(&tx, sid, context, None)?;
        if binding
            .inspection()
            .is_some_and(|saved| saved != &self.inspection)
        {
            return Err(stale());
        }
        import::verify_pick(&tx, sid, &self.inspection)?;
        let scope = agent::Scope::bind(
            &target.target.project_id,
            call.submission(),
            binding.prior.as_ref(),
        )?;
        let inquiry = match &binding.continuation {
            Some(parent) => agent::Inquiry::continued(
                scope,
                &self.inspection,
                text,
                parent,
                binding.prior.is_some(),
            )?,
            None if target.origin.is_none() => {
                agent::Inquiry::new(scope, &self.inspection, text, binding.prior.is_some())?
            }
            _ => return Err(stale()),
        };
        call.reserve(tx, target.target.reply_to.as_deref())?;
        Ok(inquiry)
    }

    pub(crate) async fn consult(
        &mut self,
        call: &selected::Call,
        inquiry: agent::Inquiry,
        store: Arc<Store>,
        worker: &CadWorker,
        target: &Submission,
    ) -> std::result::Result<(), &'static str> {
        let proposal = inquiry.decide(call).await?;
        if target.origin.is_some() && matches!(proposal.decision, lineage::Decision::Edit { .. }) {
            if !self.online.load(Ordering::Acquire) {
                return Err("unavailable");
            }
            let checked =
                continuation::reproject(store, worker, target, &self.inspection, &proposal).await;
            selected::trace(
                call.submission(),
                &self.request,
                "inspect",
                checked.as_ref().map_or_else(|e| e.code, |_| "projected"),
            );
            checked.map_err(|_| "stale")?;
        }
        self.proposal = Some(proposal);
        Ok(())
    }

    pub(crate) fn accept(
        mut self,
        store: &Store,
        conn: &Connection,
        sid: &str,
        record: &Value,
        submission: impl Into<Submission>,
    ) -> Result<()> {
        let submission = submission.into();
        let target = &submission.target;
        // Admission may have awaited a BREP query when the host disconnected.
        // A failed bridge clears its flag before taking this same writer lock.
        if !self.online.load(Ordering::Acquire) {
            return Err(unavailable());
        }
        let context = &self.inspection["source_context"];
        current(
            store,
            conn,
            &target.project_id,
            sid,
            context,
            &target.manifest_sha256,
        )?;
        let id = record["id"].as_i64().ok_or_else(Error::missing)?;
        import::verify_pick(conn, sid, &self.inspection)?;
        let binding = submission.resolve(conn, sid, context, Some(id))?;
        let text = record["text"].as_str().ok_or_else(Error::missing)?;
        let intent = if let Some(proposal) = &self.proposal {
            let scope = agent::Scope::bind(
                &target.project_id,
                record["submission_id"].as_str().ok_or_else(stale)?,
                binding.prior.as_ref(),
            )?;
            match &binding.continuation {
                Some(parent) => {
                    parent.check_intent(scope, proposal.intent, text, binding.prior.is_some())?
                }
                None if submission.origin.is_none() => {
                    scope.check(proposal.intent, text, binding.prior.is_some())?
                }
                _ => return Err(stale()),
            }
            proposal.intent
        } else {
            binding.parse(&self.inspection, text)?
        };
        let root = binding.prior.as_ref().map_or(id, |prior| prior.root);
        let context = context.to_string();
        if let Some(saved) = binding.inspection() {
            if saved != &self.inspection {
                return Err(stale());
            }
        } else {
            self.inspection["message_id"] = json!(id);
        }
        let edge = binding.freeze(&self.inspection, intent)?;
        if self.proposal.is_some_and(|p| p.decision != edge.decision) {
            return Err(stale());
        }
        // Preserve source_context for legacy receipt checking and pcb-inspect,
        // without entering any generic model, washer or attempt admission.
        conn.execute(
            "INSERT INTO conversation_source_inputs(message_id,context,outcome)
            VALUES (?1,?2,json_object('status','no_action'))",
            params![id, context],
        )?;
        let (status, result) = edge.state();
        let request = self.request;
        conn.execute(
            "INSERT INTO pcb_trials(message_id,request_id,project_id,session_id,root_message_id,
            reply_to,inspection,intent,status,result) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10)",
            params![
                id,
                request,
                target.project_id,
                sid,
                root,
                target.reply_to,
                self.inspection.to_string(),
                serde_json::to_string(&intent)?,
                status,
                result
            ],
        )?;
        edge.save(conn, &request, &self.inspection)?;
        if let Some(parent) = binding.continuation {
            parent.save(conn, &request)?;
        }
        // Keep the previous question pending until the parent guard has
        // checked this answer. Consume it in the same writer transaction.
        conn.execute(
            "UPDATE pcb_trials SET status='rejected',result=json_object('reason','stale_selection')
            WHERE session_id=?1 AND message_id<?2 AND status IN ('awaiting_input','queued','running')",
            params![sid,id],
        )?;
        Ok(())
    }
}

pub(super) fn routes(store: Arc<Store>, provider: Provider) -> Router {
    Router::new()
        .route(
            "/v1/sessions/{sid}/selected-imports/{submission_id}",
            axum::routing::put(import::upload).layer(axum::extract::DefaultBodyLimit::max(32768)),
        )
        .route("/v1/sessions/{sid}/pcb-trials/{request_id}", get(read))
        .route(
            "/v1/sessions/{sid}/pcb-trials/{request_id}/confirm",
            post(history::confirm).layer(axum::extract::DefaultBodyLimit::max(2048)),
        )
        .route(
            "/v1/sessions/{sid}/pcb-trials/{request_id}/native-download",
            post(native::download)
                .fallback(|| async { Error::new(405, "method_not_allowed", "Expected POST") })
                .layer(axum::extract::DefaultBodyLimit::max(2048)),
        )
        .route(
            "/v1/sessions/{sid}/pcb-trials/{request_id}/artifacts/{name}",
            get(bridge::download),
        )
        .layer(Extension(provider))
        .layer(middleware::from_fn(no_store))
        .with_state(store)
}

async fn read(
    State(store): State<Arc<Store>>,
    Extension(host): Extension<Arc<Host>>,
    Path((sid, request)): Path<(String, String)>,
) -> Result<Json<Value>> {
    run(store, move |s| status(s, &host.project_id, &sid, &request))
        .await
        .map(Json)
}

fn status(store: &Store, project: &str, sid: &str, request: &str) -> Result<Value> {
    let mut conn = store.connection()?;
    let tx = conn.transaction()?;
    let trial = load(&tx, project, request)?;
    if trial.sid != sid {
        return Err(Error::missing());
    }
    let context = &trial.inspection["source_context"];
    let mut view = json!({
        "session_id":sid, "project_id":project, "request_id":request,
        "message_id":trial.id, "root_message_id":trial.inspection["message_id"], "reply_to":trial.reply_to,
        "source_context":context, "manifest_sha256":trial.inspection["manifest_sha256"],
        "status":trial.status, "missing":[], "write_supported":false
    });
    Edge::decorate(&tx, request, &trial, &mut view)?;
    let state = crate::store::session(&tx, sid)?;
    if trial.status != "rejected"
        && (state["current_preview_id"] != context["base_preview_id"]
            || state["input_revision"] != context["expected_input_revision"]
            || (trial.status == "awaiting_input" && !adjacent(&tx, sid, trial.id, None)?))
    {
        view["status"] = json!("rejected");
        view["reason"] = json!("stale_selection");
    } else if trial.status == "awaiting_input" {
        view["missing"] = json!(trial.intent.missing_fields());
        view["question"] = if pocket(&trial.inspection) {
            json!("请补充槽的加深量（毫米）。")
        } else {
            json!(trial.intent.question(view.get("origin").is_some()))
        };
    } else if let Some(result) = &trial.result {
        if trial.status == "preview_only" {
            view["candidate"] = result["candidate"].clone();
            let mut confirmation = history::receipt(&tx, sid, request)?;
            let item = &result["candidate"];
            if item.get("native_file").is_some()
                && (native::review(&tx, project, &trial, request, item).is_err()
                    || confirmation
                        .as_ref()
                        .is_some_and(|c| native::check_receipt(c, project, sid, item).is_err()))
            {
                // Preserve the four-file review without advertising a damaged archive.
                if let Some(candidate) = view["candidate"].as_object_mut() {
                    candidate.remove("native_file");
                }
                confirmation = None;
            }
            view["confirmation_required"] = json!(confirmation.is_none());
            if let Some(confirmation) = confirmation {
                view["confirmation"] = confirmation;
            }
        } else {
            view["reason"] = result["reason"].clone();
        }
    }
    tx.commit()?;
    Ok(view)
}

// Shared by claim and completion, always inside the same IMMEDIATE transaction
// as the state change. Verify the original and replying messages, not just the
// numerical result or a matching geometry hash.
fn checked_job(
    store: &Store,
    conn: &Connection,
    project: &str,
    request: &str,
    t: &Trial,
) -> Result<Value> {
    let inspection = &t.inspection;
    let context = &inspection["source_context"];
    current(
        store,
        conn,
        project,
        &t.sid,
        context,
        inspection["manifest_sha256"].as_str().ok_or_else(stale)?,
    )?;
    if !latest(conn, &t.sid, t.id)? {
        return Err(stale());
    }
    linked_job(conn, project, request, t)
}

// A retained sibling has its own immutable message pair and decision.
// Only claiming and completing live work depend on it still being latest.
fn linked_job(conn: &Connection, project: &str, request: &str, t: &Trial) -> Result<Value> {
    let inspection = &t.inspection;
    let context = &inspection["source_context"];
    let selected = inspection["message_id"].as_i64().ok_or_else(stale)?;
    let linked: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM pcb_trials root
         JOIN conversation_messages a ON a.id=root.message_id
         JOIN conversation_source_inputs ai ON ai.message_id=a.id
         JOIN conversation_messages b ON b.session_id=a.session_id
         JOIN conversation_source_inputs bi ON bi.message_id=b.id
         WHERE root.message_id=?1 AND root.project_id=?2 AND root.session_id=?3
          AND a.session_id=?3 AND b.id=?4 AND root.inspection=?5
          AND ai.context=?6 AND bi.context=ai.context
          AND (?7 IS NULL OR EXISTS(SELECT 1 FROM pcb_trials p WHERE p.request_id=?7
           AND p.root_message_id=?8 AND p.session_id=?3 AND p.message_id<b.id)))",
        params![
            selected,
            project,
            t.sid,
            t.id,
            inspection.to_string(),
            context.to_string(),
            t.reply_to,
            t.root
        ],
        |r| r.get(0),
    )?;
    if !linked || selected > t.id || inspection["session_id"] != t.sid {
        return Err(stale());
    }
    let pick = saved_attachment(
        conn,
        &t.sid,
        selected,
        inspection["attachment_id"].as_str().ok_or_else(stale)?,
    )
    .map_err(|e| {
        if matches!(e.status, 404 | 422) {
            stale()
        } else {
            e
        }
    })?;
    if pick["preview_id"] != context["base_preview_id"]
        || pick["source"]["annotation"]["reference"] != inspection["reference"]
    {
        return Err(stale());
    }
    Edge::job(conn, project, request, t)
}

// Integration seam for the private host. There is intentionally no HTTP route
// for claiming or completing work, and no lease expiry or automatic takeover.
#[cfg_attr(not(test), allow(dead_code))]
pub(crate) fn claim(store: &Store, project: &str, request: &str) -> Result<Option<Value>> {
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let trial = load(&tx, project, request)?;
    if trial.status != "queued"
        || tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM pcb_trials WHERE project_id=?1 AND status='running')",
            [project],
            |r| r.get::<_, bool>(0),
        )?
    {
        return Ok(None);
    }
    let job = match checked_job(store, &tx, project, request, &trial) {
        Ok(job) => job,
        Err(e) if e.code == "stale_selection" => return reject_stale(tx, request, e),
        Err(e) => return Err(e),
    };
    tx.execute(
        "UPDATE pcb_trials SET status='running' WHERE request_id=?1 AND status='queued'",
        [request],
    )?;
    tx.commit()?;
    Ok(Some(job))
}

fn reject_stale<T>(tx: rusqlite::Transaction<'_>, request: &str, error: Error) -> Result<T> {
    tx.execute(
        "UPDATE pcb_trials SET status='rejected',result=json_object('reason',?2)
         WHERE request_id=?1",
        params![request, error.code],
    )?;
    tx.commit()?;
    Err(error)
}

/// Supply only a pre-verified candidate registration here. No CAD or host I/O
/// in the closure. The host's raw answer, including its paths, stays private.
#[cfg_attr(not(test), allow(dead_code))]
pub(crate) fn finish(
    store: &Store,
    project: &str,
    job: &Value,
    answer: &Value,
    register: impl FnOnce(&Connection) -> Result<Value>,
) -> Result<()> {
    let request = job["request_id"].as_str().ok_or_else(stale)?;
    if answer["request_id"] != request {
        return Err(stale());
    }
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let trial = load(&tx, project, request)?;
    if trial.status != "running" {
        return Err(stale());
    }
    let actual = match checked_job(store, &tx, project, request, &trial) {
        Ok(job) => job,
        Err(e) if matches!(e.code, "stale_selection" | "project_busy") => {
            return reject_stale(tx, request, e);
        }
        Err(e) => return Err(e),
    };
    if actual != *job {
        return Err(stale());
    }
    let (status, public) = match answer["status"].as_str() {
        Some("rejected") => {
            let reason = answer["reason"]
                .as_str()
                .filter(|s| {
                    !s.is_empty()
                        && s.len() <= 64
                        && s.bytes().all(|c| c.is_ascii_lowercase() || c == b'_')
                })
                .ok_or_else(stale)?;
            ("rejected", json!({"reason":reason}))
        }
        Some("preview_only") => {
            let before = job["expected_old_mm"].as_f64().ok_or_else(stale)?;
            let expected = job["lineage"]["after_mm"].as_f64().ok_or_else(stale)?;
            let direct_parent = lineage::expected_parent(&tx, project, &trial, job)?;
            if answer["write_supported"] != false
                || answer["confirmation_required"] != true
                || answer["before_mm"].as_f64() != Some(before)
                || answer["after_mm"].as_f64() != Some(expected)
                || answer["parent"]["manifest_sha256"] != direct_parent["manifest_sha256"]
                || answer["parent"]["identity"] != direct_parent["identity"]
            {
                return Err(stale());
            }
            if rect::dynamic(&trial.inspection) {
                let root = import::registered(&tx, &trial.sid)?.ok_or_else(stale)?;
                let parent = trial
                    .continuation
                    .as_ref()
                    .map_or(&root["version"], continuation::Parent::version);
                if answer["parent"] != *parent {
                    return Err(stale());
                }
            }
            let candidate = register(&tx)?;
            if !candidate.is_object() {
                return Err(stale());
            }
            if job.get("origin").is_some() || r1(&trial.inspection) || pocket(&trial.inspection) {
                // Never repair an incorrect parent supplied by a legacy
                // bridge. Reject its whole registration, including any blobs.
                if candidate["request_id"] != request
                    || candidate["candidate_id"] != answer["candidate_id"]
                    || candidate["identity"] != answer["version"]["identity"]
                    || candidate["manifest_sha256"] != answer["version"]["manifest_sha256"]
                {
                    return Err(stale());
                }
                history::verify_registered(&tx, project, &trial, request, &candidate)?;
                if candidate.get("native_file").is_some() {
                    native::recorded(&tx, &trial, request, &candidate)?;
                }
            }
            ("preview_only", json!({"candidate":candidate}))
        }
        _ => return Err(stale()),
    };
    tx.execute(
        "UPDATE pcb_trials SET status=?2,result=?3 WHERE request_id=?1 AND status='running'",
        params![request, status, public.to_string()],
    )?;
    tx.commit()?;
    Ok(())
}

#[tokio::test]
async fn selected_responses_coalesces_only_an_identical_in_flight_send() -> Result<()> {
    use std::task::{Context, Waker};
    let host = Host {
        project_id: Uuid::new_v4().to_string(),
        admission: Mutex::default(),
        bridge: None,
        mode: Mode::Responses("session".into()),
        import: false,
        create: false,
        continuation: None,
    };
    let leader = host.enter("session", "send", "original").await?.unwrap();
    let mut duplicate = std::pin::pin!(host.enter("session", "send", "original"));
    assert!(
        duplicate
            .as_mut()
            .poll(&mut Context::from_waker(Waker::noop()))
            .is_pending()
    );
    assert_eq!(
        host.enter("session", "send", "changed")
            .await
            .err()
            .unwrap()
            .code,
        "submission_conflict"
    );
    assert!(host.enter("session", "new", "other").await?.is_some());
    assert!(host.enter("other", "send", "other").await?.is_some());
    drop(leader);
    assert!(duplicate.await?.is_none());
    Ok(())
}

#[cfg(test)]
mod tests;
