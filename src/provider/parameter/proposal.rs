//! User confirmation of one checked suggestion. No provider call, new
//! interpretation of the message, or client-supplied edit is allowed here.
use super::{Change, Operation, checked_edit, dialogue, load};
use crate::{
    api::{Body, run},
    contract::{ClarificationNeed, StartParameterEdit, pending_clarification},
    provider::{Config, Provider},
    remote_worker,
    snapshot::hash,
    source_project::provider_mm,
    store::{self, Error, Result, Store},
};
use axum::{
    Extension, Json,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json, value::RawValue};
use std::sync::Arc;

#[derive(Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
struct Plan {
    session_id: String,
    question_id: String,
    message_id: i64,
    input_revision: i64,
    base_preview_id: String,
    base_input_revision: i64,
    source_commit_id: String,
    change: Change,
    summary: String,
}

fn stale() -> Error {
    Error::new(
        409,
        "proposal_stale",
        "这条建议已失效，请核对版本后重新发送要求。",
    )
}

impl Plan {
    fn bind(conn: &Connection, row: &Value, change: Change) -> Result<Self> {
        let source = dialogue(conn, row)?;
        let sid = row["session_id"].as_str().ok_or_else(stale)?;
        let base = row["base_preview_id"].as_str().ok_or_else(stale)?;
        let revision = conn
            .query_row(
                "SELECT input_revision FROM previews WHERE session_id=?1 AND id=?2",
                params![sid, base],
                |r| r.get(0),
            )
            .optional()?
            .ok_or_else(stale)?;
        Ok(Self {
            session_id: sid.into(),
            question_id: row["id"].as_str().ok_or_else(stale)?.into(),
            message_id: source.message.ok_or_else(stale)?.message_id,
            input_revision: row["input_revision"].as_i64().ok_or_else(stale)?,
            base_preview_id: base.into(),
            base_input_revision: revision,
            source_commit_id: source.source_commit_id,
            summary: Self::summary(revision, &change)?,
            change,
        })
    }

    fn summary(revision: i64, change: &Change) -> Result<String> {
        let Change {
            parameter_id,
            operation,
            current_value,
            operand,
            target_value,
            ..
        } = change;
        let label = match parameter_id.as_str() {
            "side_mm" => "边长",
            "thickness_mm" => "厚度",
            "hole_diameter_mm" => "孔径",
            _ => return Err(stale()),
        };
        let text = match operation {
            Operation::Set => format!(
                "{label}原为 {current_value} mm，建议设为 {parameter_id} = {target_value} mm"
            ),
            Operation::Increase | Operation::Decrease => {
                let action = if *operation == Operation::Increase {
                    "增加"
                } else {
                    "减少"
                };
                format!(
                    "建议将{label}（{parameter_id}）从 {current_value} mm {action} {operand} mm 至 {target_value} mm"
                )
            }
        };
        Ok(format!("修订 {revision} · {text}。"))
    }

    // Hash the compact object in the same key order as the HTTP projection.
    // All dimensions are bounded hundredths. JSON.stringify drops integral
    // fractions, so use the same spelling here for Web Crypto verification.
    fn encode(&self) -> Result<String> {
        let mut value = serde_json::to_value(self)?;
        for field in ["current_value", "operand", "target_value"] {
            let n = value["change"][field].as_f64().ok_or_else(stale)?;
            if n.fract() == 0.0 {
                value["change"][field] = json!(n as i64);
            }
        }
        Ok(value.to_string())
    }

    fn current(&self, conn: &Connection, row: &Value) -> Result<bool> {
        let session = store::session(conn, &self.session_id)?;
        Ok(session["state"] == "idle"
            && session["current_attempt_id"] == self.question_id
            && session["input_revision"] == self.input_revision
            && row["session_id"] == self.session_id
            && row["id"] == self.question_id
            && row["input_revision"] == self.input_revision
            && row["base_preview_id"] == self.base_preview_id
            && pending_clarification(row) == Some(ClarificationNeed::SourceWasherParameter))
    }

    // Settings replacement, eviction and a restart invalidate a pending ask.
    // No configuration identifier or credential needs to be persisted.
    fn pending(&self, config: &Config) -> bool {
        config.pending.iter().any(|q| {
            q.session_id == self.session_id
                && q.attempt_id == self.question_id
                && q.revision == self.input_revision
                && q.message_id == self.message_id
                && q.target["base_preview_id"] == self.base_preview_id
                && q.target["source_commit_id"] == self.source_commit_id
        })
    }

    fn recheck(&self, store: &Store, conn: &Connection, row: &Value) -> Result<()> {
        let (obs, super::Target::Washer(project, profile)) = load(store, conn, row)? else {
            return Err(stale());
        };
        let change = &self.change;
        let fresh = checked_edit(
            &obs,
            profile,
            change.parameter_id.clone(),
            change.operation,
            provider_mm(&change.operand.to_string()).ok_or_else(stale)?,
            Some(change.current_value),
        )
        .map_err(|_| stale())?;
        if fresh.direct
            || Self::bind(conn, row, fresh.change)? != *self
            || project.patched_parameter(&fresh.goal).is_err()
        {
            return Err(stale());
        }
        Ok(())
    }
}

#[test]
fn side_plan_names_the_frozen_dimension_and_result() {
    let change = Change::new("side_mm".into(), Operation::Increase, 40.0, 6.0);
    assert_eq!(
        Plan::summary(3, &change).unwrap(),
        "修订 3 · 建议将边长（side_mm）从 40 mm 增加 6 mm 至 46 mm。"
    );
}

// The planning transaction already holds the writer and the settings lock.
// Its ordinary clarification checkpoint and the plan either both commit or neither does.
pub(super) fn freeze(conn: &Connection, row: &Value, change: Change) -> Result<()> {
    let plan = Plan::bind(conn, row, change)?;
    let bytes = plan.encode()?;
    let id = hash(bytes.as_bytes());
    conn.execute(
        "INSERT INTO parameter_proposals(question_id,proposal_id,plan) VALUES (?1,?2,?3)",
        params![plan.question_id, id, bytes],
    )?;
    store::event(
        conn,
        &plan.session_id,
        &plan.question_id,
        None,
        "progress",
        json!({
            "stage":"scripted_reply", "message":plan.summary, "input_revision":plan.input_revision,
            "proposal_id":id
        }),
    )?;
    Ok(())
}

fn read(conn: &Connection, question: &str) -> Result<Option<(String, Plan)>> {
    let record: Option<(String, String)> = conn
        .query_row(
            "SELECT proposal_id,plan FROM parameter_proposals WHERE question_id=?1",
            [question],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    let Some((id, bytes)) = record else {
        return Ok(None);
    };
    if hash(bytes.as_bytes()) != id {
        return Err(stale());
    }
    let plan: Plan = serde_json::from_str(&bytes)?;
    if plan.question_id != question {
        return Err(stale());
    }
    Ok(Some((id, plan)))
}

// Preserve the original Send receipt and question. Associate the separate
// build with that message on read, including after a restart or withdrawal.
pub(crate) fn decorate(conn: &Connection, provider: &Provider, row: &mut Value) -> Result<()> {
    let aid = row["id"].as_str().ok_or_else(Error::missing)?;
    if pending_clarification(row) == Some(ClarificationNeed::SourceWasherParameter) {
        if let Some((id, plan)) = read(conn, aid)? {
            let active = plan.current(conn, row)?
                && provider
                    .config
                    .lock()
                    .unwrap()
                    .as_ref()
                    .is_some_and(|c| plan.pending(c));
            row["parameter_proposal"] =
                json!({"proposal_id":id, "can_confirm":active, "plan":plan});
        }
    } else if row["parameter_edit"].is_object()
        && row["worker_job"].is_object()
        && let Some(link) = conn
            .query_row(
                "SELECT p.question_id,p.proposal_id,json_extract(p.plan,'$.message_id')
             FROM parameter_confirmations c JOIN parameter_proposals p USING(proposal_id)
             WHERE c.attempt_id=?1",
                [aid],
                |r| {
                    Ok(json!({"confirmation_of":r.get::<_,String>(0)?,
                "proposal_id":r.get::<_,String>(1)?, "message_id":r.get::<_,i64>(2)?}))
                },
            )
            .optional()?
    {
        row["source_dialogue"] = link;
    }
    Ok(())
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Confirmation {
    proposal_id: String,
    submission_id: String,
    expected_input_revision: i64,
    base_preview_id: String,
    source_commit_id: String,
}

impl Confirmation {
    fn parse(raw: &str) -> Result<Self> {
        let bad = || Error::invalid("请提交原建议的版本标识和提交编号。");
        // Reject positional arrays and duplicate or extra fields, including
        // parameters and values, even when they happen to match the plan.
        if !raw.trim_start().starts_with('{') {
            return Err(bad());
        }
        let request: Self = serde_json::from_str(raw).map_err(|_| bad())?;
        if !uuid::Uuid::parse_str(&request.submission_id)
            .is_ok_and(|id| id.to_string() == request.submission_id && !id.is_nil())
        {
            return Err(bad());
        }
        Ok(request)
    }

    fn apply(
        self,
        store: &Store,
        provider: &Provider,
        headers: &HeaderMap,
        sid: &str,
        question: &str,
    ) -> Result<(StatusCode, Json<Value>)> {
        let mut conn = store.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let (id, plan) = read(&tx, question)?.ok_or_else(stale)?;
        if plan.session_id != sid
            || self.proposal_id != id
            || self.base_preview_id != plan.base_preview_id
            || self.source_commit_id != plan.source_commit_id
        {
            return Err(Error::reference("建议与会话、预览或源码提交不匹配。"));
        }
        if self.expected_input_revision != plan.input_revision {
            return Err(Error::new(
                409,
                "revision_conflict",
                "会话修订与建议不匹配。",
            ));
        }

        let receipt = |attempt: &str| {
            Json(json!({
                "status":"accepted", "session_id":sid, "proposal_id":id, "question_id":question,
                "submission_id":self.submission_id, "attempt_id":attempt,
                "input_revision":plan.input_revision + 1, "base_preview_id":plan.base_preview_id,
                "source_commit_id":plan.source_commit_id,
            }))
        };
        // Check identity before replay, availability only before new work.
        // The exact same request still reads its receipt after cancellation,
        // another session revision, a settings change or a process restart.
        let consumed: Option<(String, String)> = tx
            .query_row(
                "SELECT submission_id,attempt_id FROM parameter_confirmations WHERE proposal_id=?1",
                [&id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?;
        if let Some((submitted, attempt)) = consumed {
            if submitted == self.submission_id {
                return Ok((StatusCode::OK, receipt(&attempt)));
            }
            return Err(Error::new(
                409,
                "proposal_consumed",
                "这条建议已经确认，请查看原任务。",
            ));
        }
        if tx
            .prepare("SELECT 1 FROM parameter_confirmations WHERE submission_id=?1")?
            .exists([&self.submission_id])?
        {
            return Err(Error::new(
                409,
                "submission_conflict",
                "此提交编号已用于另一条建议。",
            ));
        }

        let row = store::attempt(&tx, question)?;
        if !plan.current(&tx, &row)? {
            return Err(stale());
        }
        let selection = provider
            .selected(headers)?
            .ok_or_else(|| Error::new(403, "provider_locked", "请先解锁原模型设置。"))?;
        plan.recheck(store, &tx, &row)?;
        // Same lock order as provider::dispatch. Do not let replacement of
        // the settings race the transition from pending to committed.
        let mut settings = selection.config.lock().unwrap();
        let config = settings
            .as_mut()
            .filter(|c| c.version == selection.version && plan.pending(c))
            .ok_or_else(stale)?;
        let build = remote_worker::enqueue_in(
            store,
            &tx,
            sid,
            StartParameterEdit {
                expected_input_revision: plan.input_revision,
                base_preview_id: plan.base_preview_id.clone(),
                parameter: plan.change.edit(),
            },
        )?;
        let attempt = build["id"].as_str().ok_or_else(Error::missing)?;
        let saved = tx.query_row(
            "INSERT INTO parameter_confirmations(proposal_id,submission_id,attempt_id)
                    VALUES (?1,?2,?3) RETURNING attempt_id",
            params![id, self.submission_id, attempt],
            |_| Ok(()),
        );
        if let Err(error) = saved {
            tx.rollback()?;
            // The manual admission path allocated this new attempt's empty
            // directory outside SQLite. Never recursively remove workspace data.
            let workspace = store.root().join("workspaces").join(sid).join(attempt);
            let _ = std::fs::remove_dir(workspace);
            return Err(error.into());
        }
        tx.commit()?;
        config.pending.retain(|q| q.attempt_id != question);
        Ok((StatusCode::CREATED, receipt(attempt)))
    }
}

pub(crate) async fn confirm(
    State(store): State<Arc<Store>>,
    Extension(provider): Extension<Provider>,
    Path((sid, question)): Path<(String, String)>,
    headers: HeaderMap,
    Body(raw): Body<Box<RawValue>>,
) -> Result<(StatusCode, Json<Value>)> {
    let input = Confirmation::parse(raw.get())?;
    run(store, move |s| {
        input.apply(s, &provider, &headers, &sid, &question)
    })
    .await
}
