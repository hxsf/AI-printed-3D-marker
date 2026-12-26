//! The existing acceptance event is the durable receipt. Only the manual
//! endpoints stamp it, inside the same write transaction as the new attempt.
use crate::{
    contract::ParameterSubmission,
    snapshot::hash,
    store::{self, Error, Result, Store},
};
use rusqlite::{Connection, OptionalExtension, Transaction, TransactionBehavior, params};
use serde_json::{Value, json};

pub(crate) fn acceptance(conn: &Connection, sid: &str, aid: &str) -> Result<Option<Value>> {
    Ok(conn
        .query_row(
            "SELECT id,kind,payload FROM events WHERE session_id=?1 AND attempt_id=?2
             AND kind IN ('attempt_started','attempt_corrected','attempt_resumed')
             AND json_extract(payload,'$.submission_id') IS NOT NULL",
            params![sid, aid],
            |r| {
                Ok(json!({
                    "id":r.get::<_,i64>(0)?, "session_id":sid, "attempt_id":aid,
                    "preview_id":null, "kind":r.get::<_,String>(1)?, "payload":store::parse(r.get(2)?)?
                }))
            },
        )
        .optional()?)
}

pub(crate) fn submit<T: serde::Serialize>(
    store: &Store,
    target: &str,
    input: ParameterSubmission<T>,
    create: impl FnOnce(&Transaction<'_>, T) -> Result<Value>,
) -> Result<(bool, Value)> {
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let Some(id) = input.submission_id else {
        let row = create(&tx, input.edit)?;
        tx.commit()?;
        return Ok((true, row));
    };
    // The route target is the session for a start and the previous attempt
    // for a correction. The two typed payloads have distinct revision fields.
    let digest = hash(&serde_json::to_vec(&(target, &input.edit))?);
    let prior: Option<String> = tx
        .query_row(
            "SELECT attempt_id FROM events WHERE kind IN ('attempt_started','attempt_corrected')
             AND json_extract(payload,'$.submission_id')=?1",
            [&id],
            |r| r.get(0),
        )
        .optional()?;
    if let Some(aid) = prior {
        let mut row = store::attempt(&tx, &aid)?;
        if row["acceptance_event"]["payload"]["request_sha256"] != digest {
            return Err(Error::new(
                409,
                "submission_conflict",
                "This submission ID already belongs to another parameter request",
            ));
        }
        // POST replays the original acceptance, even after cancellation or
        // completion. GET remains the authoritative view of the current state.
        row["state"] = json!("running");
        row["checkpoint"] = Value::Null;
        row["parameter_edit"]["result_preview_id"] = Value::Null;
        return Ok((false, row));
    }
    let mut row = create(&tx, input.edit)?;
    row["submission_id"] = json!(id);
    let event = &mut row["acceptance_event"];
    event["payload"]["submission_id"] = json!(id);
    event["payload"]["request_sha256"] = json!(digest);
    let saved = tx.query_row(
        "UPDATE events SET payload=?1 WHERE id=?2 AND session_id=?3 AND attempt_id=?4
         AND kind IN ('attempt_started','attempt_corrected') RETURNING id",
        params![
            event["payload"].to_string(),
            event["id"].as_i64(),
            event["session_id"].as_str(),
            event["attempt_id"].as_str()
        ],
        |_| Ok(()),
    );
    if let Err(error) = saved.and_then(|()| tx.commit()) {
        // The new attempt's empty workspace is the only non-SQL allocation.
        if let Some(path) = row["workspace_path"].as_str() {
            let _ = std::fs::remove_dir(path);
        }
        return Err(error.into());
    }
    Ok((true, row))
}
