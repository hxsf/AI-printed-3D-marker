//! One explicitly enabled, trusted local worker for fixed CAD recipes and frozen STEP.
//! This is a durable claim, not a lease. Unknown execution is never retried by the API.
use crate::{
    contract::{ManualRecessGoal, StartParameterEdit, manual_recess_value},
    parameters, rect_pocket,
    store::{Error, Result, Store, attempt, fence},
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    sync::Mutex,
    time::{Duration, Instant},
};

#[derive(Clone)]
pub(crate) struct RemoteMode {
    pub initial_decision: Option<std::path::PathBuf>,
    pub local_initial: bool,
}

// A rejected /claim proves only what the API refused. There is no authenticated
// worker heartbeat. Keep one transient observation under the Store connection
// lock so a late response cannot overwrite a newer, matching claim.
#[derive(Default)]
pub(crate) struct ClaimRejections(Mutex<Option<Rejections>>);

struct Rejections {
    head: String,
    first: Instant,
    last: Instant,
}

impl ClaimRejections {
    const FRESH: Duration = Duration::from_secs(5);

    fn observe(&self, conn: &Connection, check: &Result<()>) {
        let head = match check {
            Ok(()) => None, // Even a matching idle poll supersedes earlier refusals.
            Err(error) if error.code == "worker_owner_mismatch" => conn
                .query_row(
                    "SELECT attempt_id FROM remote_worker_jobs WHERE state='queued'
                     AND NOT EXISTS (SELECT 1 FROM remote_worker_jobs WHERE state='claimed')
                     ORDER BY rowid LIMIT 1",
                    [],
                    |row| row.get::<_, String>(0),
                )
                .ok(), // A missing or unreadable queue must not change the 409.
            Err(_) => return,
        };
        let Ok(mut record) = self.0.lock() else {
            return;
        };
        let now = Instant::now();
        *record = head.map(|head| {
            let first = record
                .as_ref()
                .filter(|r| r.head == head && now.duration_since(r.last) < Self::FRESH)
                .map_or(now, |r| r.first);
            Rejections {
                head,
                first,
                last: now,
            }
        });
    }

    pub(crate) fn remaining_ms(&self, aid: &str) -> Option<u64> {
        let record = self.0.lock().ok()?;
        let r = record.as_ref()?;
        if r.head != aid || r.last.duration_since(r.first) < Duration::from_secs(1) {
            return None;
        }
        // The browser needs a conservative display lifetime, not a timestamp.
        let left = Self::FRESH.checked_sub(r.last.elapsed())?;
        let ms = left.as_millis() as u64 / 250 * 250;
        (ms > 0).then_some(ms)
    }
}

pub(crate) mod pocket;
mod washer_message;
pub(crate) use washer_message::{WasherRequest, accept_washer, washer_base};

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

// No client-supplied scripts or paths. Re-derive the centered layout and
// specification digest from the committed dimensions on each claim.
fn pocket_binding(row: &Value) -> Result<rect_pocket::Binding> {
    let checkpoint = &row["checkpoint"];
    let binding = rect_pocket::Binding::read(&checkpoint["project"])?;
    let [l, w, _, x, y, dx, dy, _] = binding.dims100;
    if !row["base_preview_id"].is_null()
        || row["goal"]
            .as_str()
            .and_then(crate::project_dialogue::ProjectDialogue::read)
            .is_none()
        || checkpoint["schema"] != rect_pocket::CREATE_KIND
        || 2 * x + dx != l
        || 2 * y + dy != w
        || rect_pocket::Binding::created(binding.dims100)? != binding
    {
        return Err(Error::invalid("Invalid frozen pocket plan"));
    }
    Ok(binding)
}

pub(crate) fn queue_pocket(
    conn: &Connection,
    id: &str,
    revision: i64,
    project: &rect_pocket::Binding,
) -> Result<()> {
    let row = fence(conn, id, revision, true)?;
    if !row["base_preview_id"].is_null() {
        return Err(Error::invalid("Expected blank pocket target"));
    }
    enqueue_pocket(conn, id, rect_pocket::CREATE_KIND, json!(project))
}

pub(crate) fn enqueue_pocket(
    conn: &Connection,
    id: &str,
    schema: &str,
    project: Value,
) -> Result<()> {
    // The same installed FreeCAD producer handles a new root and an edit.
    // A pinned parent in the checkpoint distinguishes the two on this queue.
    let checkpoint = json!({"schema":schema,"project":project});
    if conn.execute(
        "UPDATE attempts SET checkpoint=?1 WHERE id=?2 AND checkpoint IS NULL",
        params![checkpoint.to_string(), id],
    )? != 1
    {
        return Err(Error::invalid("Pocket project already frozen"));
    }
    conn.execute(
        "INSERT INTO remote_worker_jobs(attempt_id,kind) VALUES (?1,'initial_rect_pocket')",
        [id],
    )?;
    Ok(())
}

fn supported(conn: &Connection, row: &Value) -> Result<()> {
    if row["checkpoint"]["schema"] == pocket::EDIT {
        return pocket::frozen(conn, row).map(|_| ());
    }
    if row["checkpoint"]["schema"] == rect_pocket::CREATE_KIND {
        return pocket_binding(row).map(|_| ());
    }
    if let Some(goal) = row["goal"]
        .as_str()
        .and_then(crate::source_edit::SourceGoal::read)
    {
        return washer(
            conn,
            row["base_preview_id"].as_str().ok_or_else(Error::missing)?,
        )?
        .patched_source(&goal)
        .map(|_| ());
    }
    if row["base_preview_id"].is_null()
        && row["goal"]
            .as_str()
            .and_then(crate::project_dialogue::ProjectDialogue::read)
            .is_some()
        && let Some(project) = crate::project_dialogue::accepted_project(&row["checkpoint"])
    {
        return project.validate();
    }
    let goal = row["goal"]
        .as_str()
        .and_then(ManualRecessGoal::read)
        .filter(|goal| manual_recess_value(goal.depth_mm) == Some(goal.depth_mm));
    let base = row["base_preview_id"].as_str();
    if goal.is_none()
        || base.is_none()
        || parameters::declared_value(conn, base.unwrap())?.is_none()
    {
        return Err(Error::new(
            422,
            "remote_worker_unsupported",
            "The parameter worker only accepts the declared public B recess parameter",
        ));
    }
    Ok(())
}

pub(crate) struct Dispatch {
    pub kind: String,
    pub state: String,
    pub worker: Option<String>,
}

// Both phases occupy the same unique slot and project write lock. Only an
// explicit unconfirmed reservation proves CAD has never been authorized.
pub(crate) fn dispatch(conn: &Connection, id: &str) -> Result<Option<Dispatch>> {
    Ok(conn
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
        .optional()?)
}

fn receipt(conn: &Connection, id: &str) -> Result<Value> {
    let row = attempt(conn, id)?;
    let Dispatch {
        kind,
        state,
        worker,
    } = dispatch(conn, id)?.ok_or_else(Error::missing)?;
    let mut result = json!({"id":id,"attempt_id":id,"session_id":row["session_id"],
        "input_revision":row["input_revision"],"base_preview_id":row["base_preview_id"],
        "goal":row["goal"],"state":state,"worker_id":worker,"attempt_state":row["state"]});
    if kind == "washer_hole" {
        let base = row["base_preview_id"].as_str().ok_or_else(Error::missing)?;
        result["kind"] = json!(kind);
        result["model_uid"] = row["model_uid"].clone();
        result["frozen_project"] = serde_json::to_value(washer(conn, base)?)?;
        result["parameter_diff_base"] = serde_json::to_value(diff_base(conn, base)?)?;
    } else if kind == "initial_rect_pocket" {
        result["kind"] = json!(kind);
        result["model_uid"] = row["model_uid"].clone();
        result["frozen_project"] = if row["base_preview_id"].is_string() {
            pocket::frozen(conn, &row)?
        } else {
            json!(pocket_binding(&row)?)
        };
    } else if kind == "initial_square_washer" {
        supported(conn, &row)?;
        let project = crate::project_dialogue::accepted_project(&row["checkpoint"])
            .ok_or_else(|| Error::invalid("Initial job has no frozen plan"))?;
        result["kind"] = json!(kind);
        result["model_uid"] = row["model_uid"].clone();
        result["frozen_project"] = serde_json::to_value(project)?;
    } else if kind == "frozen_step" {
        result["step"] = json!(crate::step_import::binding(conn, id)?.ok_or_else(Error::missing)?);
    } else if kind != "manual_recess" {
        return Err(Error::invalid("Unknown Worker job kind"));
    }
    Ok(result)
}

fn washer(conn: &Connection, base: &str) -> Result<crate::source_project::ProjectGoal> {
    let (dimensions, declaration): (Value, Vec<u8>) = conn.query_row(
        "SELECT p.parameters,a.content FROM previews p JOIN snapshot_artifacts a ON p.id=a.preview_id
         WHERE p.id=?1 AND a.name='source/editable_parameters.py'", [base], |r| {
            Ok((crate::store::parse(r.get(0)?)?, r.get(1)?))
        })?;
    crate::source_project::ProjectGoal::from_parameters(dimensions)
        .and_then(|project| project.with_declaration(&declaration))
        .ok_or_else(|| Error::invalid("Expected a fixed square washer"))
}

fn diff_base(conn: &Connection, base: &str) -> Result<crate::source_edit::ParameterDiffBase> {
    let identity: Value = conn.query_row(
        "SELECT cad_identity FROM preview_snapshots WHERE preview_id=?1",
        [base],
        |r| crate::store::parse(r.get(0)?),
    )?;
    crate::source_edit::ParameterDiffBase::read(conn, base, &identity)
}

pub(crate) fn pending(conn: &Connection, sid: &str) -> Result<bool> {
    Ok(conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM remote_worker_jobs j JOIN attempts a ON a.id=j.attempt_id
         WHERE a.session_id=?1 AND j.state IN ('queued','claimed'))",
        [sid],
        |row| row.get(0),
    )?)
}

// This runs inside the message's existing IMMEDIATE transaction: no committed
// message/attempt can be stranded between a decision and durable job admission.
// The executable is an explicit administrator opt-in, never supplied by a request.
pub(crate) fn freeze_initial(
    store: &Store,
    conn: &Connection,
    sid: &str,
    message: i64,
    executable: &std::path::Path,
) -> Result<()> {
    let id: Option<String> = conn
        .query_row(
            "SELECT attempt_id FROM conversation_source_inputs WHERE message_id=?1",
            [message],
            |row| row.get(0),
        )
        .optional()?
        .flatten();
    let Some(id) = id else {
        return Ok(());
    };
    let row = attempt(conn, &id)?;
    if row["session_id"] == sid && !row["base_preview_id"].is_null() {
        return Ok(()); // Parameter admission already queued this message atomically.
    }
    if row["session_id"] != sid || row["base_preview_id"] != Value::Null {
        return Err(Error::invalid(
            "Initial message lost its empty-session binding",
        ));
    }
    let observation = store.project_observation_in(conn, &id)?;
    let decision = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .map_err(|_| Error::internal("Cannot start local decision runtime"))?
        .block_on(crate::project_dialogue::decide_local(
            executable,
            &serde_json::to_vec(&observation)?,
        ))
        .map_err(|_| {
            Error::new(
                422,
                "initial_decision_failed",
                "Local initial-project decision failed or timed out",
            )
        })?;
    queue_initial(
        store,
        conn,
        &id,
        crate::project_dialogue::ProjectDecisionInput {
            input_revision: row["input_revision"].as_i64().ok_or_else(Error::missing)?,
            decision,
        },
    )
}

// Select the current installed recipe only when freezing a new Worker root.
// A later claim reads that checkpoint, and edits recover the parent's
// declaration from its archive. Neither upgrades an existing source tree.
pub(crate) fn queue_initial(
    store: &Store,
    conn: &Connection,
    id: &str,
    input: crate::project_dialogue::ProjectDecisionInput,
) -> Result<()> {
    if store
        .accept_worker_project_decision_in(conn, id, input)?
        .is_some()
    {
        conn.execute(
            "INSERT INTO remote_worker_jobs(attempt_id,kind) VALUES (?1,'initial_square_washer')",
            [id],
        )?;
    }
    Ok(())
}

pub(crate) fn validate_initial_archive(
    conn: &Connection,
    row: &Value,
    worker: &str,
    snapshot: &crate::snapshot::ValidatedSnapshot,
    complete: bool,
) -> Result<()> {
    owner(conn, worker, false)?;
    let id = row["id"].as_str().ok_or_else(Error::missing)?;
    let job = receipt(conn, id)?;
    let editing = job["kind"] == "washer_hole";
    let pocket = job["kind"] == "initial_rect_pocket";
    if (!editing && !pocket && job["kind"] != "initial_square_washer")
        || job["state"] != "claimed"
        || job["worker_id"] != worker
        || !complete
        || (!pocket && editing == row["base_preview_id"].is_null())
    {
        return Err(Error::new(
            422,
            "worker_initial_binding",
            "Initial archive must complete its claimed Worker job",
        ));
    }
    if pocket && row["base_preview_id"].is_string() {
        return pocket::validate(&job["frozen_project"], snapshot);
    }
    let project = if editing {
        let base = row["base_preview_id"].as_str().ok_or_else(Error::missing)?;
        let goal =
            crate::source_edit::SourceGoal::read(row["goal"].as_str().ok_or_else(Error::missing)?)
                .ok_or_else(Error::missing)?;
        let parent = washer(conn, base)?;
        let project = parent.patched_source(&goal)?;
        if goal.parameter.is_none() {
            crate::parameter_diff::validate_result(
                snapshot,
                &job["parameter_diff_base"]["identity"],
            )?;
            project.validate_cut(
                &parent,
                &rect_pocket::artifact_json(snapshot, "diff/diff.json")?,
            )?;
        }
        project
    } else {
        let exists: bool = conn.query_row(
            "SELECT EXISTS(SELECT 1 FROM previews WHERE session_id=?1)",
            [row["session_id"].as_str().ok_or_else(Error::missing)?],
            |r| r.get(0),
        )?;
        if exists {
            return Err(Error::new(
                409,
                "worker_initial_root_exists",
                "Initial session already has an archived root",
            ));
        }
        if pocket {
            if !rect_pocket::identity(&snapshot.identity, id, rect_pocket::KIND) {
                return Err(Error::invalid("Pocket does not belong to this attempt"));
            }
            let proof = rect_pocket::artifact_json(snapshot, "provenance.json")?;
            let version = json!({
                "identity":snapshot.identity,
                "manifest_sha256":rect_pocket::artifact(snapshot,"manifest.json")?.sha256,
                "fcstd_sha256":rect_pocket::artifact(snapshot,"model.FCStd")?.sha256,
            });
            return pocket_binding(row)?.check_root(snapshot, &version, &proof);
        }
        crate::project_dialogue::accepted_project(&row["checkpoint"])
            .ok_or_else(|| Error::invalid("Missing frozen initial plan"))?
    };
    project.validate()?;
    project.verify_result(&row["model_uid"], snapshot)?;
    let expected = project
        .files()
        .into_iter()
        .map(|(name, text)| (format!("source/{name}"), text.into_bytes()))
        .collect::<std::collections::BTreeMap<_, _>>();
    let actual = snapshot
        .artifacts
        .iter()
        .filter(|asset| asset.name.starts_with("source/") && asset.name != "source/inventory.json")
        .map(|asset| (asset.name.clone(), asset.bytes.clone()))
        .collect::<std::collections::BTreeMap<_, _>>();
    if expected != actual {
        return Err(Error::new(
            422,
            "worker_initial_source_mismatch",
            "Initial archive must contain only the exact frozen three-file recipe",
        ));
    }
    Ok(())
}

pub(crate) fn enqueue(
    store: &Store,
    sid: &str,
    input: crate::contract::ParameterSubmission<StartParameterEdit>,
) -> Result<(bool, Value)> {
    crate::parameters::submit(store, sid, input, |tx, edit| {
        enqueue_in(store, tx, sid, edit)
    })
}

// A confirmed proposal must share the entire manual admission path and
// commit the matching receipt in the very same write transaction.
pub(crate) fn enqueue_in(
    store: &Store,
    tx: &rusqlite::Transaction<'_>,
    sid: &str,
    input: StartParameterEdit,
) -> Result<Value> {
    if crate::projects::pending_worker(tx, sid)? {
        return Err(Error::new(
            409,
            "worker_job_pending",
            "This session's worker job has not been settled",
        ));
    }
    let goal = store.parameter_edit_goal_in(tx, sid, input)?;
    let kind = if ManualRecessGoal::read(&goal.goal).is_some() {
        "manual_recess"
    } else {
        let base = goal.base_preview_id.as_deref().ok_or_else(Error::missing)?;
        let source = crate::source_edit::SourceGoal::read(&goal.goal).ok_or_else(Error::missing)?;
        let (project, _) = washer_base(store, tx, base, Some(&source))?.ok_or_else(|| {
            Error::new(
                422,
                "remote_worker_unsupported",
                "仅支持内置方垫片和公开 B 样件的声明参数。",
            )
        })?;
        project.patched_parameter(&source)?;
        "washer_hole"
    };
    let row = store.start_attempt_in(tx, sid, goal, false)?;
    supported(tx, &row)?;
    let aid = row["id"].as_str().ok_or_else(Error::missing)?;
    tx.execute(
        "INSERT INTO remote_worker_jobs(attempt_id,kind) VALUES (?1,?2)",
        [aid, kind],
    )?;
    Ok(row)
}

pub(crate) fn claim(store: &Store, worker: &str) -> Result<Value> {
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let check = owner(&tx, worker, true);
    store.claim_rejections.observe(&tx, &check);
    check?;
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
            "SELECT attempt_id FROM remote_worker_jobs WHERE state='queued' ORDER BY rowid",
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
        if crate::step_import::binding(&tx, &id)?.is_none() {
            supported(&tx, &row)?;
        }
        tx.execute("UPDATE remote_worker_jobs SET state='claimed',worker_id=?2 WHERE attempt_id=?1 AND state='queued'", params![id, worker])?;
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
    use crate::contract::{
        FinishAttempt, Outcome, ParameterEdit, RECESS_PARAMETER_ID, StartAttempt,
    };
    use std::sync::{Arc, Barrier};

    const WORKER: &str = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
    const OTHER: &str = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
    const JOURNAL: &str = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";

    fn enqueue(store: &Store, sid: &str, edit: StartParameterEdit) -> Result<Value> {
        let input = crate::contract::ParameterSubmission {
            submission_id: None,
            edit,
        };
        super::enqueue(store, sid, input).map(|(_, row)| row)
    }

    // Storage-only fixture: use the shipped B identity/profile, without running CAD.
    fn base(store: &Store) -> (String, String) {
        let sid = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        let import = store
            .start_attempt(
                &sid,
                StartAttempt {
                    expected_input_revision: 0,
                    base_preview_id: None,
                    goal: "fixture import".into(),
                },
            )
            .unwrap();
        let aid = import["id"].as_str().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        let manifest_bytes = include_bytes!("../artifacts/cad-sample/b-counterbore/manifest.json");
        let manifest: Value = serde_json::from_slice(manifest_bytes).unwrap();
        {
            let conn = store.connection().unwrap();
            conn.execute("INSERT INTO previews(id,session_id,attempt_id,input_revision,source_python,parameters,geometry_refs,stl,sha256)
                VALUES (?1,?2,?3,1,'fixture',?4,'[]',x'00','fixture')",
                params![pid,sid,aid,manifest["parameters"].to_string()]).unwrap();
            conn.execute("INSERT INTO preview_snapshots(preview_id,cad_identity,manifest_sha256) VALUES (?1,?2,?3)",
                params![pid,manifest["identity"].to_string(),crate::snapshot::hash(manifest_bytes)]).unwrap();
            conn.execute(
                "UPDATE sessions SET current_preview_id=?1 WHERE id=?2",
                params![pid, sid],
            )
            .unwrap();
        }
        store
            .finish(
                aid,
                FinishAttempt {
                    input_revision: 1,
                    outcome: Outcome::Completed,
                },
            )
            .unwrap();
        (sid, pid)
    }

    fn input(pid: &str) -> StartParameterEdit {
        StartParameterEdit {
            expected_input_revision: 1,
            base_preview_id: pid.into(),
            parameter: ParameterEdit {
                parameter_id: RECESS_PARAMETER_ID.into(),
                value: 1.23,
            },
        }
    }

    fn acknowledge(revision: i64) -> CompleteInput {
        CompleteInput {
            worker_id: WORKER.into(),
            input_revision: revision,
        }
    }

    fn confirmation(journal: &str) -> ConfirmInput {
        ConfirmInput {
            worker_id: WORKER.into(),
            input_revision: 2,
            journal_id: journal.into(),
        }
    }

    #[test]
    fn remote_enqueue_is_atomic_and_checks_selected_public_profile() {
        let dir = tempfile::tempdir().unwrap();
        let store = Store::open(dir.path().into()).unwrap();
        let (sid, pid) = base(&store);
        let (other, _) = base(&store);
        let before = store.session(&sid).unwrap();
        assert_eq!(
            enqueue(&store, &other, input(&pid)).unwrap_err().code,
            "invalid_reference"
        );
        let mut bad = input(&pid);
        bad.parameter.parameter_id = "hole_radius".into();
        assert_eq!(
            enqueue(&store, &sid, bad).unwrap_err().code,
            "invalid_parameter"
        );
        store.connection().unwrap().execute_batch("CREATE TRIGGER reject_job BEFORE INSERT ON remote_worker_jobs BEGIN SELECT RAISE(ABORT,'test rollback'); END;").unwrap();
        assert!(enqueue(&store, &sid, input(&pid)).is_err());
        assert_eq!(store.session(&sid).unwrap(), before);
        let conn = store.connection().unwrap();
        assert_eq!(
            conn.query_row(
                "SELECT count(*) FROM attempts WHERE session_id=?1",
                [&sid],
                |row| row.get::<_, i64>(0)
            )
            .unwrap(),
            1
        );
        assert_eq!(
            conn.query_row("SELECT count(*) FROM remote_worker_jobs", [], |row| row
                .get::<_, i64>(0))
                .unwrap(),
            0
        );
        conn.execute_batch("DROP TRIGGER reject_job").unwrap();
        drop(conn);
        let row = enqueue(&store, &sid, input(&pid)).unwrap();
        assert_eq!(row["base_preview_id"], pid);
        assert_eq!(row["input_revision"], 2);
        assert_eq!(
            enqueue(&store, &sid, input(&pid)).unwrap_err().code,
            "worker_job_pending"
        );
    }

    #[test]
    fn v16_worker_queue_retains_claim_owner_and_fifo_on_upgrade() {
        let dir = tempfile::tempdir().unwrap();
        let store = Store::open(dir.path().into()).unwrap();
        let mut ids = Vec::new();
        for _ in 0..3 {
            let (sid, pid) = base(&store);
            let row = enqueue(&store, &sid, input(&pid)).unwrap();
            ids.push(row["id"].as_str().unwrap().to_owned());
        }
        assert_eq!(claim(&store, WORKER).unwrap()["job"]["state"], "reserved");
        let claimed = confirm(&store, &ids[0], confirmation(JOURNAL)).unwrap();
        // Recreate the old job shape in this disposable fixture, including
        // non-contiguous rowids. The attachment table did not exist in v16.
        store.connection().unwrap().execute_batch(
            "DROP TABLE remote_worker_reservations;
             DROP INDEX one_claimed_remote_worker_job;
             ALTER TABLE remote_worker_jobs RENAME TO initial_jobs;
             CREATE TABLE remote_worker_jobs(
                attempt_id TEXT PRIMARY KEY REFERENCES attempts(id),
                kind TEXT NOT NULL CHECK(kind='manual_recess'),
                state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN ('queued','claimed','settled')),
                worker_id TEXT,
                CHECK((state='queued' AND worker_id IS NULL) OR state='settled' OR
                      (state='claimed' AND worker_id IS NOT NULL)));
             CREATE UNIQUE INDEX one_claimed_remote_worker_job ON remote_worker_jobs(state) WHERE state='claimed';
             INSERT INTO remote_worker_jobs(rowid,attempt_id,kind,state,worker_id)
                SELECT rowid*11,attempt_id,kind,state,worker_id FROM initial_jobs;
             DROP TABLE initial_jobs;
             DROP TABLE conversation_files;
             PRAGMA user_version=16;"
        ).unwrap();
        drop(store);
        let store = Store::open(dir.path().into()).unwrap();
        assert_eq!(
            claim(&store, OTHER).unwrap_err().code,
            "worker_owner_mismatch"
        );
        assert_eq!(claim(&store, WORKER).unwrap()["job"], claimed["job"]);
        assert_eq!(
            confirm(&store, &ids[0], confirmation(JOURNAL))
                .unwrap_err()
                .code,
            "worker_confirmation_mismatch"
        );
        let rows: Vec<i64> = store
            .connection()
            .unwrap()
            .prepare("SELECT rowid FROM remote_worker_jobs ORDER BY rowid")
            .unwrap()
            .query_map([], |r| r.get(0))
            .unwrap()
            .collect::<rusqlite::Result<_>>()
            .unwrap();
        assert_eq!(rows, vec![11, 22, 33]);
        for (i, id) in ids.iter().enumerate() {
            let receipt = claim(&store, WORKER).unwrap();
            assert_eq!(receipt["resumed"], i == 0);
            assert_eq!(receipt["job"]["id"], *id);
            assert!(receipt["job"].get("step").is_none());
            if i > 0 {
                assert_eq!(receipt["job"]["state"], "reserved");
                confirm(&store, id, confirmation(&uuid::Uuid::new_v4().to_string())).unwrap();
            }
            store
                .finish(
                    id,
                    FinishAttempt {
                        input_revision: 2,
                        outcome: Outcome::Failed,
                    },
                )
                .unwrap();
            complete(&store, id, acknowledge(2)).unwrap();
        }
        assert!(claim(&store, WORKER).unwrap()["job"].is_null());
    }

    #[test]
    fn remote_claim_is_global_owned_durable_and_explicitly_settled() {
        let dir = tempfile::tempdir().unwrap();
        let store = Store::open(dir.path().into()).unwrap();
        let (sid, pid) = base(&store);
        let (sid2, pid2) = base(&store);
        let first = enqueue(&store, &sid, input(&pid)).unwrap();
        let second = enqueue(&store, &sid2, input(&pid2)).unwrap();
        let aid = first["id"].as_str().unwrap();
        let fresh = claim(&store, WORKER).unwrap();
        assert_eq!(fresh["job"]["id"], aid);
        assert_eq!(fresh["resumed"], false);
        assert_eq!(claim(&store, WORKER).unwrap()["resumed"], true);
        assert_eq!(
            claim(&store, OTHER).unwrap_err().code,
            "worker_owner_mismatch"
        );
        assert_eq!(
            complete(&store, aid, acknowledge(2)).unwrap_err().code,
            "worker_job_running"
        );
        assert_eq!(
            complete(&store, aid, acknowledge(1)).unwrap_err().code,
            "revision_conflict"
        );
        assert_eq!(fresh["job"]["state"], "reserved");
        let authorized = confirm(&store, aid, confirmation(JOURNAL)).unwrap();
        assert_eq!(authorized["job"]["state"], "claimed");
        assert_eq!(
            authorized,
            confirm(&store, aid, confirmation(JOURNAL)).unwrap()
        );
        store
            .finish(
                aid,
                FinishAttempt {
                    input_revision: 2,
                    outcome: Outcome::Failed,
                },
            )
            .unwrap();
        assert_eq!(claim(&store, WORKER).unwrap()["job"]["id"], aid);
        // Recovery uses stale_attempt to settle a cancelled reservation. A
        // different journal must never enter that path for an active claim.
        assert_eq!(
            confirm(&store, aid, confirmation(OTHER)).unwrap_err().code,
            "worker_confirmation_mismatch"
        );
        assert_eq!(
            confirm(&store, aid, confirmation(JOURNAL))
                .unwrap_err()
                .code,
            "stale_attempt"
        );
        drop(store);
        let store = Store::open(dir.path().into()).unwrap();
        let replay = claim(&store, WORKER).unwrap();
        assert_eq!(replay["job"]["id"], aid);
        assert_eq!(replay["resumed"], true);
        assert_eq!(
            read(&store, aid, OTHER).unwrap_err().code,
            "worker_owner_mismatch"
        );
        let wrong = CompleteInput {
            worker_id: OTHER.into(),
            input_revision: 2,
        };
        assert_eq!(
            complete(&store, aid, wrong).unwrap_err().code,
            "worker_owner_mismatch"
        );
        let receipt = complete(&store, aid, acknowledge(2)).unwrap();
        assert_eq!(receipt["released"], true);
        assert_eq!(receipt["job"]["state"], "settled");
        assert_eq!(complete(&store, aid, acknowledge(2)).unwrap(), receipt);
        let next = claim(&store, WORKER).unwrap();
        assert_eq!(next["job"]["id"], second["id"]);
        // Neither a late confirmation for the old attempt nor reuse of the
        // same journal on a different job can authorize the next launch.
        assert_eq!(
            confirm(&store, aid, confirmation(JOURNAL))
                .unwrap_err()
                .code,
            "stale_attempt"
        );
        assert_eq!(
            confirm(
                &store,
                second["id"].as_str().unwrap(),
                confirmation(JOURNAL)
            )
            .unwrap_err()
            .code,
            "worker_confirmation_mismatch"
        );
        assert_eq!(claim(&store, WORKER).unwrap()["job"], next["job"]);
    }

    #[test]
    fn remote_failed_reservation_rolls_back_slot_and_owner() {
        let dir = tempfile::tempdir().unwrap();
        let store = Store::open(dir.path().into()).unwrap();
        let (sid, pid) = base(&store);
        let job = enqueue(&store, &sid, input(&pid)).unwrap();
        store
            .connection()
            .unwrap()
            .execute_batch(
                "CREATE TRIGGER reject_reservation BEFORE INSERT ON remote_worker_reservations
             BEGIN SELECT RAISE(ABORT,'test rollback'); END;",
            )
            .unwrap();
        assert!(claim(&store, WORKER).is_err());
        store
            .connection()
            .unwrap()
            .execute_batch("DROP TRIGGER reject_reservation")
            .unwrap();
        let fresh = claim(&store, OTHER).unwrap();
        assert_eq!(fresh["resumed"], false);
        assert_eq!(fresh["job"]["state"], "reserved");
        assert_eq!(fresh["job"]["id"], job["id"]);
    }

    #[test]
    fn remote_two_connections_claim_exactly_once() {
        let dir = tempfile::tempdir().unwrap();
        let store = Store::open(dir.path().into()).unwrap();
        let (sid, pid) = base(&store);
        let row = enqueue(&store, &sid, input(&pid)).unwrap();
        let stores = [
            Store::open(dir.path().into()).unwrap(),
            Store::open(dir.path().into()).unwrap(),
        ];
        let barrier = Arc::new(Barrier::new(2));
        let handles = stores
            .into_iter()
            .map(|store| {
                let barrier = barrier.clone();
                std::thread::spawn(move || {
                    barrier.wait();
                    claim(&store, WORKER).unwrap()
                })
            })
            .collect::<Vec<_>>();
        let responses = handles
            .into_iter()
            .map(|thread| thread.join().unwrap())
            .collect::<Vec<_>>();
        assert!(responses.iter().all(|item| item["job"]["id"] == row["id"]));
        assert!(
            responses
                .iter()
                .all(|item| item["job"]["state"] == "reserved")
        );
        assert_eq!(
            responses
                .iter()
                .filter(|item| item["resumed"] == false)
                .count(),
            1
        );
        assert_eq!(
            responses
                .iter()
                .filter(|item| item["resumed"] == true)
                .count(),
            1
        );
        assert_eq!(
            store
                .connection()
                .unwrap()
                .query_row(
                    "SELECT count(*) FROM remote_worker_jobs WHERE state='claimed'",
                    [],
                    |row| row.get::<_, i64>(0)
                )
                .unwrap(),
            1
        );
        let aid = row["id"].as_str().unwrap();
        let grants = std::thread::scope(|scope| {
            let handles = [JOURNAL, OTHER].map(|journal| {
                let connection = Store::open(dir.path().into()).unwrap();
                let gate = barrier.clone();
                scope.spawn(move || {
                    gate.wait();
                    confirm(&connection, aid, confirmation(journal))
                })
            });
            handles.map(|h| h.join().unwrap())
        });
        assert_eq!(grants.iter().filter(|grant| grant.is_ok()).count(), 1);
        assert_eq!(
            grants
                .iter()
                .find_map(|grant| grant.as_ref().err())
                .unwrap()
                .code,
            "worker_confirmation_mismatch"
        );
        let winner = grants.into_iter().find_map(Result::ok).unwrap();
        let matching = confirmation(winner["journal_id"].as_str().unwrap());
        assert_eq!(confirm(&store, aid, matching).unwrap(), winner);
    }

    #[test]
    fn remote_only_stale_queued_jobs_are_skipped_and_generic_attempts_are_not_claimed() {
        let dir = tempfile::tempdir().unwrap();
        let store = Store::open(dir.path().into()).unwrap();
        let (sid, pid) = base(&store);
        let queued = enqueue(&store, &sid, input(&pid)).unwrap();
        store
            .start_attempt(
                &sid,
                StartAttempt {
                    expected_input_revision: 2,
                    base_preview_id: Some(pid),
                    goal: "unmanaged import".into(),
                },
            )
            .unwrap();
        assert_eq!(
            claim(&store, WORKER).unwrap(),
            json!({"job":null,"resumed":false})
        );
        assert_eq!(
            store
                .connection()
                .unwrap()
                .query_row(
                    "SELECT state FROM remote_worker_jobs WHERE attempt_id=?1",
                    [queued["id"].as_str().unwrap()],
                    |row| row.get::<_, String>(0)
                )
                .unwrap(),
            "settled"
        );
        assert_eq!(store.session(&sid).unwrap()["state"], "running");
    }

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
