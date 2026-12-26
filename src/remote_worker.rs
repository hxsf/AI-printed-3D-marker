//! One dedicated Worker converts frozen STEP attachments into read-only previews.
//! Claims are durable. A restart never grants permission to run a claimed job twice.
use crate::store::{Error, Result, Store, attempt, fence};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::Deserialize;
use serde_json::{Value, json};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct WorkerInput {
    pub worker_id: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct CompleteInput {
    pub worker_id: String,
    pub input_revision: i64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ConfirmInput {
    worker_id: String,
    input_revision: i64,
    journal_id: String,
}

fn canonical_id(value: &str) -> Result<()> {
    if uuid::Uuid::parse_str(value).is_ok_and(|id| id.to_string() == value) {
        Ok(())
    } else {
        Err(Error::invalid(
            "Worker, job and journal IDs must be canonical UUIDs",
        ))
    }
}

pub(crate) fn owner(conn: &Connection, worker: &str, initialize: bool) -> Result<()> {
    canonical_id(worker)?;
    let saved: Option<String> = conn
        .query_row(
            "SELECT worker_id FROM remote_worker_owner WHERE id=1",
            [],
            |row| row.get(0),
        )
        .optional()?;
    match saved {
        Some(saved) if saved == worker => Ok(()),
        None if initialize => {
            conn.execute(
                "INSERT INTO remote_worker_owner(id,worker_id) VALUES (1,?1)",
                [worker],
            )?;
            Ok(())
        }
        _ => Err(Error::new(
            409,
            "worker_owner_mismatch",
            "This store belongs to another worker, or no worker has claimed it",
        )),
    }
}

pub(crate) struct Dispatch {
    pub kind: String,
    pub state: String,
    pub worker: Option<String>,
}

// Both phases occupy the same unique slot and project write lock. Only an
// explicit unconfirmed reservation proves CAD has never been authorized.
pub(crate) fn dispatch(conn: &Connection, id: &str) -> Result<Option<Dispatch>> {
    let job = conn
        .query_row(
            "SELECT j.kind,
                CASE WHEN j.state='claimed' AND r.attempt_id IS NOT NULL AND r.journal_id IS NULL
                     THEN 'reserved' ELSE j.state END, j.worker_id
             FROM remote_worker_jobs j LEFT JOIN remote_worker_reservations r USING(attempt_id)
             WHERE j.attempt_id=?1",
            [id],
            |row| {
                Ok(Dispatch {
                    kind: row.get(0)?,
                    state: row.get(1)?,
                    worker: row.get(2)?,
                })
            },
        )
        .optional()?;
    // An old claim still owns the global slot. Never resume a different job
    // type, silently release it or grant access through generic attempt APIs.
    if job.as_ref().is_some_and(|job| job.kind != "frozen_step") {
        return Err(Error::new(
            409,
            "worker_job_unsupported",
            "This Worker can only resume a frozen STEP import",
        ));
    }
    Ok(job)
}

fn receipt(conn: &Connection, id: &str) -> Result<Value> {
    let job = dispatch(conn, id)?.ok_or_else(Error::missing)?;
    let step = crate::step_import::binding(conn, id)?.ok_or_else(Error::missing)?;
    let row = attempt(conn, id)?;
    Ok(
        json!({"id":id,"attempt_id":id,"session_id":row["session_id"],
        "input_revision":row["input_revision"],"base_preview_id":row["base_preview_id"],
        "goal":row["goal"],"state":job.state,"worker_id":job.worker,
        "attempt_state":row["state"],"step":step}),
    )
}

pub(crate) fn claim(store: &Store, worker: &str) -> Result<Value> {
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    owner(&tx, worker, true)?;
    let claimed: Option<String> = tx
        .query_row(
            "SELECT attempt_id FROM remote_worker_jobs WHERE state='claimed'",
            [],
            |row| row.get(0),
        )
        .optional()?;
    if let Some(id) = claimed {
        let job = receipt(&tx, &id)?;
        if job["worker_id"] != worker {
            return Err(Error::new(
                409,
                "worker_owner_mismatch",
                "The outstanding job belongs to another worker",
            ));
        }
        // Even a terminal attempt stays claimed until its owner confirms settlement.
        let response = json!({"job":job,"resumed":true});
        tx.commit()?;
        return Ok(response);
    }
    let queued = {
        let mut query = tx.prepare(
            "SELECT attempt_id FROM remote_worker_jobs WHERE kind='frozen_step' AND state='queued' ORDER BY rowid",
        )?;
        query
            .query_map([], |row| row.get::<_, String>(0))?
            .collect::<std::result::Result<Vec<_>, _>>()?
    };
    for id in queued {
        let row = attempt(&tx, &id)?;
        let revision = row["input_revision"].as_i64().ok_or_else(Error::missing)?;
        if let Err(error) = fence(&tx, &id, revision, true) {
            if error.code != "stale_attempt" {
                return Err(error);
            }
            // Never dispatched: it is safe to discard only this stale queued entry.
            tx.execute("UPDATE remote_worker_jobs SET state='settled',step_bytes=NULL WHERE attempt_id=?1 AND state='queued'", [&id])?;
            continue;
        }
        tx.execute(
            "UPDATE remote_worker_jobs SET state='claimed',worker_id=?2
             WHERE attempt_id=?1 AND kind='frozen_step' AND state='queued'",
            params![id, worker],
        )?;
        tx.execute(
            "INSERT INTO remote_worker_reservations(attempt_id) VALUES (?1)",
            [&id],
        )?;
        let response = json!({"job":receipt(&tx, &id)?,"resumed":false});
        tx.commit()?;
        return Ok(response);
    }
    tx.commit()?;
    Ok(json!({"job":null,"resumed":false}))
}

fn owned_job(conn: &Connection, id: &str, worker: &str) -> Result<Value> {
    canonical_id(id)?;
    owner(conn, worker, false)?;
    let job = receipt(conn, id)?;
    if job["worker_id"] != worker {
        return Err(Error::new(
            409,
            "worker_owner_mismatch",
            "This job has not been claimed by this worker",
        ));
    }
    Ok(job)
}

pub(crate) fn read(store: &Store, id: &str, worker: &str) -> Result<Value> {
    let conn = store.connection()?;
    Ok(json!({"job":owned_job(&conn, id, worker)?}))
}

fn matching_job(conn: &Connection, id: &str, worker: &str, revision: i64) -> Result<Value> {
    let job = owned_job(conn, id, worker)?;
    if job["input_revision"].as_i64() != Some(revision) {
        return Err(Error::new(
            409,
            "revision_conflict",
            "Worker must use the claimed revision",
        ));
    }
    Ok(job)
}

pub(crate) fn confirm(store: &Store, id: &str, input: ConfirmInput) -> Result<Value> {
    canonical_id(&input.journal_id)?;
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let mut job = matching_job(&tx, id, &input.worker_id, input.input_revision)?;
    let mismatch = || {
        Error::new(
            409,
            "worker_confirmation_mismatch",
            "This reservation cannot be confirmed by this journal",
        )
    };
    // Check the original journal before reporting a cancellation: only that
    // journal can prove it never spawned after losing a confirmation reply.
    if job["state"] == "claimed" {
        let same: bool = tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM remote_worker_reservations
             WHERE attempt_id=?1 AND journal_id=?2)",
            params![id, input.journal_id],
            |row| row.get(0),
        )?;
        if !same {
            return Err(mismatch());
        }
    }
    fence(&tx, id, input.input_revision, true)?;
    if job["state"] != "claimed" {
        if job["state"] != "reserved"
            || tx.execute(
                "UPDATE OR IGNORE remote_worker_reservations SET journal_id=?2
                 WHERE attempt_id=?1 AND journal_id IS NULL",
                params![id, input.journal_id],
            )? != 1
        {
            return Err(mismatch());
        }
        job["state"] = json!("claimed");
    }
    tx.commit()?;
    Ok(json!({"job":job, "journal_id":input.journal_id}))
}

pub(crate) fn complete(store: &Store, id: &str, input: CompleteInput) -> Result<Value> {
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let job = matching_job(&tx, id, &input.worker_id, input.input_revision)?;
    if !matches!(
        job["attempt_state"].as_str(),
        Some("completed" | "failed" | "superseded")
    ) {
        return Err(Error::new(
            409,
            "worker_job_running",
            "The attempt must be terminal before its owner releases the claim",
        ));
    }
    tx.execute(
        "UPDATE remote_worker_jobs SET state='settled',step_bytes=NULL WHERE attempt_id=?1 AND state='claimed'",
        [id],
    )?;
    let response = json!({"job":receipt(&tx, id)?,"released":true});
    tx.commit()?;
    Ok(response)
}

#[cfg(test)]
mod tests {
    use super::*;

    const WORKER: &str = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
    const OTHER: &str = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";

    #[test]
    fn remote_empty_claim_pins_worker_and_rejects_noncanonical_identity() {
        let dir = tempfile::tempdir().unwrap();
        let store = Store::open(dir.path().into()).unwrap();
        assert_eq!(claim(&store, "worker").unwrap_err().code, "bad_input");
        assert_eq!(claim(&store, WORKER).unwrap()["job"], Value::Null);
        drop(store);
        let store = Store::open(dir.path().into()).unwrap();
        assert_eq!(
            claim(&store, OTHER).unwrap_err().code,
            "worker_owner_mismatch"
        );
        assert_eq!(claim(&store, WORKER).unwrap()["job"], Value::Null);
    }
}
