//! Startup-only recovery of single-worker messages awaiting an API decision.
use crate::{
    message_source::SourceContext,
    project_dialogue::ProjectDialogue,
    store::{Error, Result, Store, event, finish_attempt},
};
use rusqlite::TransactionBehavior;
use serde_json::{Value, json};
use std::fs::{File, OpenOptions};

impl Store {
    /// Keep this handle alive while serving the dedicated single-worker data directory.
    pub fn start_single_worker(&self) -> Result<File> {
        let owner = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(self.root().join("agent-supervisor.lock"))?;
        owner.try_lock().map_err(|error| {
            Error::new(
                503,
                "agent_manager_lock",
                format!("Cannot lock API data directory: {error}"),
            )
        })?;
        // A managed Agent can have the same initial dialogue but an external
        // execution. Never infer its termination from the absence of a Worker job.
        if self.root().join("agent-sockets").try_exists()? {
            return Ok(owner);
        }
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        // A local decision commits with admission. An online decision commits
        // its checkpoint and job together, or finishes the attempt. Only the
        // interval before that commit can leave this exact unfinished binding.
        let pending = {
            let mut query = tx.prepare(
                "SELECT a.id,s.id,a.input_revision,a.goal,m.id,i.context,i.outcome
                 FROM sessions s JOIN attempts a ON a.id=s.current_attempt_id
                     AND a.session_id=s.id AND a.input_revision=s.input_revision
                 JOIN conversation_source_inputs i ON i.attempt_id=a.id
                 JOIN conversation_messages m ON m.id=i.message_id AND m.session_id=s.id
                 WHERE a.state='running' AND s.state='running'
                   AND a.checkpoint IS NULL AND a.base_preview_id IS NULL AND s.current_preview_id IS NULL
                   AND NOT EXISTS (SELECT 1 FROM remote_worker_jobs WHERE attempt_id=a.id)
                   AND NOT EXISTS (SELECT 1 FROM previews WHERE session_id=s.id OR attempt_id=a.id)
                   AND EXISTS (
                       SELECT 1 FROM events e WHERE e.session_id=s.id AND e.attempt_id=a.id
                         AND e.kind IN ('attempt_started','attempt_corrected')
                         AND CASE WHEN json_valid(e.payload) THEN
                             json_extract(e.payload,'$.message_id')=m.id AND
                             json_extract(e.payload,'$.input_revision')=a.input_revision END
                   )",
            )?;
            query
                .query_map([], |row| {
                    let aid: String = row.get(0)?;
                    let revision: i64 = row.get(2)?;
                    let goal: String = row.get(3)?;
                    let message: i64 = row.get(4)?;
                    let context: String = row.get(5)?;
                    let outcome: String = row.get(6)?;
                    let Some(dialogue) = ProjectDialogue::read(&goal) else {
                        return Ok(None);
                    };
                    let Ok(context) = serde_json::from_str::<SourceContext>(&context) else {
                        return Ok(None);
                    };
                    let accepted = json!({
                        "status": "accepted", "attempt_id": aid,
                        "base_preview_id": null, "source_commit_id": null
                    });
                    if dialogue.message_id != message
                        || revision <= 0
                        || context.expected_input_revision.checked_add(1) != Some(revision)
                        || context.base_preview_id.is_some()
                        || context.source_commit_id.is_some()
                        || (context.clarification_of.is_some()
                            && context.clarification_of != dialogue.clarification_of)
                        || serde_json::from_str::<Value>(&outcome).ok() != Some(accepted)
                    {
                        return Ok(None);
                    }
                    Ok(Some((aid, row.get::<_, String>(1)?, revision)))
                })?
                .collect::<rusqlite::Result<Vec<_>>>()?
        };
        let edits = crate::provider::interrupted_edits(&tx)?;
        for (aid, sid, revision) in pending.into_iter().flatten().chain(edits) {
            event(
                &tx,
                &sid,
                &aid,
                None,
                "progress",
                json!({
                    "input_revision": revision, "stage": "scripted_reply", "code": "provider_interrupted",
                    "message": "工作台重启，模型请求中断。消息已保存，未启动 CAD。如需继续，请重新发送。"
                }),
            )?;
            finish_attempt(&tx, &aid, &sid, "failed")?;
        }
        tx.commit()?;
        Ok(owner)
    }
}
