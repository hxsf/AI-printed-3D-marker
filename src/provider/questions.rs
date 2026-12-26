//! Only explicit ask suspensions survive an API restart. No credentials, raw
//! tool transcript, provider version or source bytes are written to this table.
use super::{Config, Provider, Question, Selection};
use crate::{
    api::run,
    contract::{CLARIFICATION_SCHEMA, ClarificationNeed},
    snapshot::hash,
    store::{Error, Result, Store, parse},
};
use axum::{
    Extension, Json,
    body::Bytes,
    extract::{Path, State},
    http::HeaderMap,
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::Deserialize;
use serde_json::{Value, json};
use std::sync::Arc;

impl Config {
    fn destination(&self) -> String {
        // Both values are normalized printable ASCII. Do not fingerprint the key.
        hash(format!("{}\n{}", self.base, self.model).as_bytes())
    }

    pub(super) fn suspend(
        &self,
        db: &Connection,
        question: &Question,
        resume: Value,
    ) -> Result<()> {
        db.execute(
            "INSERT OR REPLACE INTO model_questions(session_id,attempt_id,destination,generation,resume)
                VALUES (?1,?2,?3,?4,?5)",
            params![question.session_id,question.attempt_id,self.destination(),
                    hash(self.version.as_bytes()),resume.to_string()],
        )?;
        Ok(())
    }

    // An explicit save supersedes a running configuration. On the first
    // save after startup, keep only questions for this same destination.
    pub(super) fn activate(&self, db: &Connection, first: bool) -> Result<()> {
        db.execute(
            "DELETE FROM model_questions WHERE NOT ?1 OR destination<>?2",
            params![first, self.destination()],
        )?;
        Ok(())
    }
}

fn stale() -> Error {
    Error::new(
        409,
        "source_clarification_stale",
        "请先恢复这条追问，或另发新要求。",
    )
}

#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
enum Action {
    Status {},
    Authorize {},
}

impl Selection {
    fn pending(&self, db: &Connection, sid: &str, id: &str) -> Result<Option<(bool, Question)>> {
        let state = self.config.lock().unwrap();
        let config = state
            .as_ref()
            .filter(|c| c.version == self.version)
            .ok_or_else(stale)?;
        // The session cursor, frozen dispatch and final checkpoint must agree.
        // No client-supplied selection, path or transcript enters this query.
        let pending = db.query_row(
            "SELECT q.generation, q.resume, a.input_revision, i.message_id,
                    json_extract(i.outcome,'$.decision'), a.base_preview_id,
                    json_extract(i.context,'$.source_commit_id'),
                    json_extract(a.checkpoint,'$.after_build_preview_id')
               FROM model_questions q JOIN sessions s ON s.id=q.session_id
               JOIN attempts a ON a.id=q.attempt_id AND a.session_id=s.id
               JOIN conversation_source_inputs i ON i.attempt_id=a.id
               JOIN conversation_messages m ON m.id=i.message_id AND m.session_id=s.id
              WHERE s.id=?1 AND s.state='idle' AND s.current_attempt_id=?2
                AND a.id=?2 AND a.input_revision=s.input_revision AND a.state='completed'
                AND q.destination=?3 AND json_extract(a.checkpoint,'$.schema')=?4
                AND json_extract(a.checkpoint,'$.need')=?5
                AND json_extract(a.checkpoint,'$.provider_tool')='ask'
                AND (json_type(a.checkpoint,'$.after_build_preview_id') IS NULL
                     OR json_type(a.checkpoint,'$.after_build_preview_id')='text')
                AND json_extract(a.checkpoint,'$.message_id')=i.message_id
                AND json_extract(a.checkpoint,'$.question')=json_extract(q.resume,'$.clarification.question')
                AND json_extract(i.context,'$.base_preview_id') IS a.base_preview_id",
            params![sid,id,config.destination(),CLARIFICATION_SCHEMA,
                serde_json::to_value(ClarificationNeed::SourceQuestion)?.as_str()],
            |r| Ok((r.get::<_,String>(0)? == self.generation(), Question {
                session_id:sid.to_owned(), attempt_id:id.to_owned(),
                revision:r.get(2)?,message_id:r.get(3)?,
                target:json!([r.get::<_,String>(4)?,r.get::<_,Option<String>>(5)?,r.get::<_,Option<String>>(6)?]),
                resume:Some(parse(r.get(1)?)?),
            },r.get::<_,Option<String>>(7)?)),
        ).optional()?;
        let Some((authorized, mut question, built)) = pending else {
            return Ok(None);
        };
        if let Some(preview) = built {
            let Some((decision, commit)) =
                crate::message_source::after_build_target(db, sid, id, &preview)?
            else {
                return Ok(None);
            };
            question.target = json!([decision, preview, commit]);
        }
        Ok(Some((authorized, question)))
    }

    pub(crate) fn bind_question(
        db: &Connection,
        selected: Option<&mut Self>,
        sid: &str,
        id: &str,
    ) -> Result<()> {
        let selected = selected.ok_or_else(stale)?;
        let Some((true, question)) = selected.pending(db, sid, id)? else {
            return Err(stale());
        };
        selected.answer = Some(question);
        Ok(())
    }
}

pub(crate) async fn handle(
    State(store): State<Arc<Store>>,
    Extension(provider): Extension<Provider>,
    Path((sid, id)): Path<(String, String)>,
    headers: HeaderMap,
    body: Bytes,
) -> Result<Json<Value>> {
    let selected = provider
        .selected(&headers)?
        .ok_or_else(|| Error::new(403, "provider_off", "请先解锁工作台并配置原来的模型。"))?;
    let action: Action =
        serde_json::from_slice(&body).map_err(|_| Error::invalid("请选择查询或恢复追问。"))?;
    Ok(Json(run(store, move |store| {
        let mut db = store.connection()?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let status = match selected.pending(&tx, &sid, &id)? {
            None => "stale",
            Some((true,_)) => "ready",
            Some((false,_)) if matches!(action,Action::Status {}) => "authorization_required",
            Some((false,_)) => {
                tx.execute("UPDATE model_questions SET generation=?1 WHERE session_id=?2 AND attempt_id=?3",
                            params![selected.generation(),sid,id])?;
                "ready"
            }
        };
        tx.commit()?;
        Ok(json!({"session_id":sid,"attempt_id":id,"status":status}))
    }).await?))
}
