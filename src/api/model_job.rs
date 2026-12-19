//! Session-facing view of modeling work. The job projection exposes no
//! Worker or journal identity. STEP uses its own cancellation protocol.
use crate::{
    remote_worker::dispatch,
    store::{Error, Result, Store, attempt, event, fence, finish_attempt_as, session},
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde_json::{Value, json};

const CANCELLED: &str = "worker_job_cancelled";

struct Job {
    phase: &'static str,
    cancellation: Option<i64>,
}

impl Job {
    fn view(&self) -> Value {
        json!({"phase": self.phase, "can_stop": self.phase == "queued"})
    }
}

fn lookup(conn: &Connection, aid: &str) -> Result<Option<Job>> {
    let Some(job) = dispatch(conn, aid)?.filter(|job| {
        matches!(
            job.kind.as_str(),
            "manual_recess" | "initial_square_washer" | "washer_hole"
        )
    }) else {
        return Ok(None);
    };
    let (outcome, current, reservation): (String, bool, bool) = conn.query_row(
        "SELECT a.state, s.state='running' AND s.current_attempt_id IS a.id
                AND s.input_revision=a.input_revision,
                EXISTS(SELECT 1 FROM remote_worker_reservations WHERE attempt_id=a.id)
         FROM attempts a JOIN sessions s ON s.id=a.session_id WHERE a.id=?1",
        [aid],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
    )?;
    let mut cancellation = None;
    let phase = match (job.state.as_str(), outcome.as_str()) {
        ("queued", "running") if current && !reservation && job.worker.is_none() => "queued",
        ("reserved", "running") => "reserved",
        ("claimed", "running") if reservation => {
            // Confirmation permits a launch. Only the producer's post-spawn
            // progress report says a CAD build was actually started.
            let started: bool = conn.query_row(
                "SELECT EXISTS(SELECT 1 FROM events e JOIN attempts a ON a.id=e.attempt_id
                 WHERE a.id=?1 AND e.session_id=a.session_id AND e.kind='progress'
                   AND json_extract(e.payload,'$.stage')='cad_build')",
                [aid],
                |row| row.get(0),
            )?;
            if started { "running" } else { "authorized" }
        }
        ("claimed" | "reserved", "completed" | "failed" | "superseded") => "settling",
        ("settled", "completed") => "completed",
        ("settled", "superseded") => "superseded",
        ("settled", "failed") => {
            if !reservation && job.worker.is_none() {
                cancellation = conn
                    .query_row(
                        "SELECT e.id FROM events e JOIN attempts a ON a.id=e.attempt_id
                         WHERE a.id=?1 AND e.session_id=a.session_id AND e.preview_id IS NULL
                           AND e.kind='progress' AND json_extract(e.payload,'$.code')=?2
                           AND json_extract(e.payload,'$.input_revision')=a.input_revision",
                        params![aid, CANCELLED],
                        |row| row.get(0),
                    )
                    .optional()?;
            }
            if cancellation.is_some() {
                "cancelled"
            } else {
                "failed"
            }
        }
        // In particular, a pre-confirmation-protocol claim may already be executing.
        _ => "unknown",
    };
    Ok(Some(Job {
        phase,
        cancellation,
    }))
}

pub(super) fn read_session(store: &Store, sid: &str) -> Result<Value> {
    let mut conn = store.connection()?;
    let tx = conn.transaction()?;
    let mut row = session(&tx, sid)?;
    if let Some(aid) = row["current_attempt_id"].as_str()
        && let Some(job) = lookup(&tx, aid)?
    {
        // Live queue evidence belongs to this session poll, never to the
        // historical attempt or the authorization/cancellation decision.
        if job.phase == "queued"
            && let Some(ms) = store.claim_rejections.remaining_ms(aid)
        {
            row["recent_worker_claim_rejection"] = json!("worker_owner_mismatch");
            row["recent_worker_claim_rejection_ttl_ms"] = json!(ms);
        }
        row["worker_job"] = job.view();
    }
    tx.commit()?;
    Ok(row)
}

pub(super) fn read_attempt(
    store: &Store,
    aid: &str,
    provider: &crate::provider::Provider,
) -> Result<Value> {
    let mut conn = store.connection()?;
    let tx = conn.transaction()?;
    let mut row = attempt(&tx, aid)?;
    if let Some(job) = lookup(&tx, aid)? {
        row["worker_job"] = job.view();
    }
    crate::provider::proposal::decorate(&tx, provider, &mut row)?;
    tx.commit()?;
    Ok(row)
}

pub(super) fn stop(store: &Store, sid: &str, aid: &str, revision: i64) -> Result<Value> {
    let mut conn = store.connection()?;
    // The same write boundary as /claim and /confirm. Never release the
    // global slot, transfer ownership or settle a dispatched job here.
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let original = attempt(&tx, aid)?;
    if original["session_id"] != sid {
        return Err(Error::reference("Stop attempt must belong to this session"));
    }
    if original["input_revision"].as_i64() != Some(revision) {
        return Err(Error::new(
            409,
            "stale_attempt",
            "Stop revision does not match",
        ));
    }
    let denied = || {
        Error::new(
            409,
            "worker_job_not_queued",
            "Only unclaimed modeling jobs can be cancelled",
        )
    };
    let job = lookup(&tx, aid)?.ok_or_else(denied)?;
    let receipt = |id: Value| {
        json!({
            "session_id":sid, "attempt_id":aid, "input_revision":revision,
            "status":"cancelled", "event_id":id
        })
    };
    // Check the original binding before replay, even after a successor starts.
    if let Some(id) = job.cancellation {
        return Ok(receipt(json!(id)));
    }
    fence(&tx, aid, revision, true)?;
    if job.phase != "queued"
        || tx.execute(
            "UPDATE remote_worker_jobs SET state='settled'
             WHERE attempt_id=?1 AND state='queued' AND worker_id IS NULL
               AND NOT EXISTS(SELECT 1 FROM remote_worker_reservations WHERE attempt_id=?1)",
            [aid],
        )? != 1
    {
        return Err(denied());
    }
    // A manual edit has no conversation message of its own. Keep its target
    // identifiable in the history when another edit follows.
    let edit = &original["parameter_edit"];
    let message = match (edit["parameter_id"].as_str(), edit["value"].as_f64()) {
        (Some("recess_depth_mm"), Some(depth)) => {
            format!("孔深 {depth} mm 的修改已取消排队，未启动建模。")
        }
        _ => "已取消排队，未启动建模。".to_owned(),
    };
    let saved = event(
        &tx,
        sid,
        aid,
        None,
        "progress",
        json!({"input_revision":revision, "code":CANCELLED, "message":message}),
    )?;
    finish_attempt_as(&tx, aid, sid, "failed", "cancelled")?;
    tx.commit()?;
    Ok(receipt(saved["id"].clone()))
}
