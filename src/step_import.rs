//! Typed single-Worker STEP origin. The client supplies bytes, never a source
//! bundle, workspace, existing session ID or a converter command.
use crate::{
    api::{Body, run},
    contract::SnapshotInput,
    projects, remote_worker,
    snapshot::{self, StagedStep},
    store::{Error, Result, Store, fence, finish_attempt},
};
use axum::{
    Json, Router,
    body::to_bytes,
    extract::{DefaultBodyLimit, Path, Request, State},
    http::{StatusCode, header},
    routing::{post, put},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{sync::Arc, time::Duration};

pub(crate) fn routes() -> Router<Arc<Store>> {
    Router::new()
        .route(
            "/v1/projects/{pid}/step-sessions/{submission}",
            put(admit).get(read).delete(cancel),
        )
        .route(
            "/v1/worker/jobs/{id}/step-input",
            post(input).layer(DefaultBodyLimit::max(1024)),
        )
        .route(
            "/v1/worker/jobs/{id}/step-result",
            post(result).layer(DefaultBodyLimit::max(12 * 1024 * 1024)),
        )
}

#[derive(Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Binding {
    project_id: String,
    session_id: String,
    attempt_id: String,
    sha256: String,
    byte_length: usize,
}

pub(crate) fn binding(conn: &Connection, aid: &str) -> Result<Option<Binding>> {
    let binding = conn
        .query_row(
            "SELECT m.project_id, a.session_id, j.step_sha256, j.step_size
         FROM remote_worker_jobs j JOIN attempts a ON a.id=j.attempt_id
         JOIN project_sessions m ON m.session_id=a.session_id
         WHERE j.attempt_id=?1 AND j.kind='frozen_step'
           AND a.input_revision=1 AND a.base_preview_id IS NULL",
            [aid],
            |r| {
                Ok(Binding {
                    project_id: r.get(0)?,
                    session_id: r.get(1)?,
                    attempt_id: aid.to_owned(),
                    sha256: r.get(2)?,
                    byte_length: r.get(3)?,
                })
            },
        )
        .optional()?;
    Ok(binding)
}

pub(crate) fn reject_generic(conn: &Connection, aid: &str) -> Result<()> {
    let Some(job) = remote_worker::dispatch(conn, aid)? else {
        return Ok(());
    };
    if job.kind == "frozen_step" {
        return Err(Error::new(
            409,
            "step_claim_required",
            "Only the claimed STEP worker can finish this attempt",
        ));
    }
    if matches!(job.state.as_str(), "queued" | "reserved") {
        return Err(Error::new(
            409,
            "worker_confirmation_required",
            "Worker execution has not been confirmed",
        ));
    }
    if job.state == "settled" {
        return Err(Error::new(
            409,
            "stale_attempt",
            "This Worker job has already been settled",
        ));
    }
    Ok(())
}

// No raw data, paths or worker ID in project responses. Terminal receipts
// outlive the temporary bytes, also for failed/cancelled idempotent retries.
pub(crate) fn status(conn: &Connection, sid: &str) -> Result<Option<Value>> {
    Ok(conn
        .query_row(
            "SELECT m.project_id,m.submission_id,a.id,j.step_sha256,j.step_size,p.id,
               CASE WHEN j.cancelled THEN 'cancelled'
                    WHEN a.state='completed' AND p.id IS NOT NULL THEN 'ready'
                    WHEN a.state!='running' THEN 'failed' ELSE j.state END
             FROM attempts a JOIN project_sessions m ON m.session_id=a.session_id
             JOIN remote_worker_jobs j ON j.attempt_id=a.id AND j.kind='frozen_step'
             LEFT JOIN previews p ON p.attempt_id=a.id AND p.session_id=a.session_id
             WHERE a.session_id=?1 AND a.input_revision=1",
            [sid],
            |r| {
                Ok(json!({
                    "project_id": r.get::<_, String>(0)?,
                    "submission_id": r.get::<_, String>(1)?,
                    "session_id": sid,
                    "attempt_id": r.get::<_, String>(2)?,
                    "input_revision": 1,
                    "sha256": r.get::<_, String>(3)?,
                    "byte_length": r.get::<_, usize>(4)?,
                    "preview_id": r.get::<_, Option<String>>(5)?,
                    "state": r.get::<_, String>(6)?,
                    "read_only": true
                }))
            },
        )
        .optional()?)
}

// Shared transport only. Chat files never enter STEP validation or conversion.
pub(crate) async fn bounded_step_bytes(req: Request, limit: usize) -> Result<axum::body::Bytes> {
    let headers = req.headers();
    if headers
        .get(header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        != Some("model/step")
        || headers.contains_key(header::CONTENT_ENCODING)
    {
        return Err(Error::new(
            415,
            "step_media_type",
            "Send raw model/step bytes",
        ));
    }
    let large = || {
        let size = if limit.is_multiple_of(1024 * 1024) {
            format!("{} MiB", limit / (1024 * 1024))
        } else {
            format!("{} KiB", limit / 1024)
        };
        Error::new(413, "step_too_large", format!("STEP exceeds {size}"))
    };
    if let Some(len) = headers.get(header::CONTENT_LENGTH)
        && len
            .to_str()
            .ok()
            .and_then(|v| v.parse::<usize>().ok())
            .is_none_or(|n| n > limit)
    {
        return Err(large());
    }
    // The length header is optional. Bound chunked uploads and their duration too.
    let data = tokio::time::timeout(Duration::from_secs(15), to_bytes(req.into_body(), limit))
        .await
        .map_err(|_| Error::new(408, "step_timeout", "Incomplete STEP upload"))?
        .map_err(|_| large())?;
    Ok(data)
}

async fn admit(
    State(store): State<Arc<Store>>,
    Path((pid, key)): Path<(String, String)>,
    req: Request,
) -> Result<(StatusCode, Json<Value>)> {
    let data = bounded_step_bytes(req, StagedStep::MAX_BYTES).await?;
    if !data.starts_with(b"ISO-10303-21;")
        || !data.trim_ascii_end().ends_with(b"END-ISO-10303-21;")
        || !data
            .iter()
            .all(|b| b.is_ascii_graphic() || matches!(b, b' ' | b'\t' | b'\r' | b'\n'))
    {
        return Err(Error::new(
            422,
            "invalid_step",
            "Expected one ASCII STEP exchange file",
        ));
    }
    run(store, move |s| {
        let digest = snapshot::hash(&data);
        let mut conn = s.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let (sid, created) = projects::reserve_step(&tx, &pid, &key, &digest)?;
        if created {
            let aid = s.start_step_in(&tx, &sid)?;
            tx.execute(
                "INSERT INTO remote_worker_jobs(attempt_id,kind,step_sha256,step_size,step_bytes)
                        VALUES(?1,'frozen_step',?2,?3,?4)",
                params![aid, digest, data.len(), data.as_ref()],
            )?;
        }
        let receipt = status(&tx, &sid)?.ok_or_else(Error::missing)?;
        tx.commit()?;
        Ok((
            if created {
                StatusCode::ACCEPTED
            } else {
                StatusCode::OK
            },
            Json(receipt),
        ))
    })
    .await
}

fn lookup(conn: &Connection, pid: &str, key: &str) -> Result<Value> {
    let sid: String = conn
        .query_row(
            "SELECT session_id FROM project_sessions WHERE project_id=?1 AND submission_id=?2",
            params![pid, key],
            |r| r.get(0),
        )
        .optional()?
        .ok_or_else(Error::missing)?;
    status(conn, &sid)?.ok_or_else(Error::missing)
}

async fn read(
    State(store): State<Arc<Store>>,
    Path((pid, key)): Path<(String, String)>,
) -> Result<Json<Value>> {
    run(store, move |s| {
        lookup(&*s.connection()?, &pid, &key).map(Json)
    })
    .await
}

async fn cancel(
    State(store): State<Arc<Store>>,
    Path((pid, key)): Path<(String, String)>,
) -> Result<Json<Value>> {
    run(store, move |s| {
        let mut conn = s.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let row = lookup(&tx, &pid, &key)?;
        match row["state"].as_str() {
            Some("cancelled") => return Ok(Json(row)),
            Some("queued" | "claimed") => (),
            _ => {
                return Err(Error::new(
                    409,
                    "step_terminal",
                    "A terminal import cannot be cancelled",
                ));
            }
        }
        let aid = row["attempt_id"].as_str().unwrap();
        let sid = row["session_id"].as_str().unwrap();
        fence(&tx, aid, 1, true)?;
        finish_attempt(&tx, aid, sid, "failed")?;
        // An executing worker keeps its claim until process cleanup is proven.
        tx.execute(
            "UPDATE remote_worker_jobs SET cancelled=1,step_bytes=NULL,
            state=CASE WHEN state='queued' THEN 'settled' ELSE state END WHERE attempt_id=?1",
            [aid],
        )?;
        let saved = lookup(&tx, &pid, &key)?;
        tx.commit()?;
        Ok(Json(saved))
    })
    .await
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Claim {
    worker_id: String,
    input_revision: i64,
    step: Binding,
}

impl Claim {
    fn check(&self, conn: &Connection, aid: &str) -> Result<()> {
        remote_worker::owner(conn, &self.worker_id, false)?;
        let claimed = remote_worker::dispatch(conn, aid)?.is_some_and(|job| {
            job.state == "claimed"
                && job.kind == "frozen_step"
                && job.worker.as_ref() == Some(&self.worker_id)
        });
        if !claimed || binding(conn, aid)?.as_ref() != Some(&self.step) {
            return Err(Error::new(
                409,
                "step_claim_mismatch",
                "STEP job does not match this claim",
            ));
        }
        fence(conn, aid, self.input_revision, true)?;
        Ok(())
    }

    fn bytes(&self, store: &Store, aid: &str) -> Result<Vec<u8>> {
        let conn = store.connection()?;
        self.check(&conn, aid)?;
        let data: Vec<u8> = conn.query_row(
            "SELECT step_bytes FROM remote_worker_jobs WHERE attempt_id=?1",
            [aid],
            |r| r.get(0),
        )?;
        if data.len() != self.step.byte_length || snapshot::hash(&data) != self.step.sha256 {
            return Err(Error::new(
                409,
                "step_bytes_changed",
                "STEP staging mismatch",
            ));
        }
        Ok(data)
    }
}

async fn input(
    State(store): State<Arc<Store>>,
    Path(aid): Path<String>,
    Body(claim): Body<Claim>,
) -> Result<Json<Value>> {
    run(store, move |s| {
        Ok(Json(
            json!({"data_base64":STANDARD.encode(claim.bytes(s,&aid)?)}),
        ))
    })
    .await
}

#[derive(Deserialize)]
#[serde(tag = "outcome", rename_all = "snake_case", deny_unknown_fields)]
enum Outcome {
    Ready {
        claim: Claim,
        snapshot: SnapshotInput,
    },
    Failed {
        claim: Claim,
    },
}

async fn result(
    State(store): State<Arc<Store>>,
    Path(aid): Path<String>,
    Body(outcome): Body<Outcome>,
) -> Result<Json<Value>> {
    run(store, move |s| {
        let (claim, validated) = match outcome {
            Outcome::Ready { claim, snapshot } => {
                let data = claim.bytes(s, &aid)?;
                let staged = StagedStep::claimed(&data, &claim.step.sha256)?;
                (claim, Some(snapshot::validate_step(snapshot, staged)?))
            }
            Outcome::Failed { claim } => (claim, None),
        };
        let mut conn = s.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        // Conversion and snapshot decoding did not hold the lock. Cancellation
        // or a late response must lose to the current durable attempt fence.
        claim.check(&tx, &aid)?;
        if let Some(snapshot) = validated {
            s.archive_step_in(&tx, &aid, &snapshot)?;
        } else {
            finish_attempt(&tx, &aid, &claim.step.session_id, "failed")?;
        }
        tx.execute(
            "UPDATE remote_worker_jobs SET step_bytes=NULL WHERE attempt_id=?1",
            [&aid],
        )?;
        let saved = status(&tx, &claim.step.session_id)?.ok_or_else(Error::missing)?;
        tx.commit()?;
        Ok(Json(saved))
    })
    .await
}
