//! One explicitly enabled, trusted local worker for fixed public B edits and frozen STEP.
//! This is a durable claim, not a lease. Unknown execution is never retried by the API.
use crate::{
    contract::{ManualRecessGoal, StartParameterEdit, manual_recess_value},
    parameters,
    store::{Error, Result, Store, attempt, fence},
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::Deserialize;
use serde_json::{Value, json};

#[derive(Clone, Copy)]
pub(crate) struct RemoteMode;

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

fn canonical_id(value: &str) -> Result<()> {
    if uuid::Uuid::parse_str(value).is_ok_and(|id| id.to_string() == value) {
        Ok(())
    } else {
        Err(Error::invalid("Worker and job IDs must be canonical UUIDs"))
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

fn supported(conn: &Connection, row: &Value) -> Result<()> {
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

fn receipt(conn: &Connection, id: &str) -> Result<Value> {
    let row = attempt(conn, id)?;
    let (state, worker): (String, Option<String>) = conn
        .query_row(
            "SELECT state,worker_id FROM remote_worker_jobs WHERE attempt_id=?1",
            [id],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?
        .ok_or_else(Error::missing)?;
    let mut job = json!({"id":id,"attempt_id":id,"session_id":row["session_id"],
        "input_revision":row["input_revision"],"base_preview_id":row["base_preview_id"],
        "goal":row["goal"],"state":state,"worker_id":worker,"attempt_state":row["state"]});
    if let Some(binding) = crate::step_import::binding(conn, id)? {
        job["step"] = json!(binding);
    }
    Ok(job)
}

pub(crate) fn enqueue(store: &Store, sid: &str, input: StartParameterEdit) -> Result<Value> {
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    if crate::projects::pending_worker(&tx, sid)? {
        return Err(Error::new(
            409,
            "worker_job_pending",
            "This session's worker job has not been settled",
        ));
    }
    let goal = store.parameter_edit_goal_in(&tx, sid, input)?;
    if ManualRecessGoal::read(&goal.goal).is_none() {
        return Err(Error::new(
            422,
            "remote_worker_unsupported",
            "The remote worker does not execute source edits or initial projects",
        ));
    }
    let row = store.start_attempt_in(&tx, sid, goal, false)?;
    supported(&tx, &row)?;
    let aid = row["id"].as_str().ok_or_else(Error::missing)?;
    tx.execute(
        "INSERT INTO remote_worker_jobs(attempt_id,kind) VALUES (?1,'manual_recess')",
        [aid],
    )?;
    tx.commit()?;
    Ok(row)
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
        let response = json!({"job":receipt(&tx, &id)?,"resumed":false});
        tx.commit()?;
        return Ok(response);
    }
    tx.commit()?;
    Ok(json!({"job":null,"resumed":false}))
}

pub(crate) fn read(store: &Store, id: &str, worker: &str) -> Result<Value> {
    canonical_id(id)?;
    let conn = store.connection()?;
    owner(&conn, worker, false)?;
    let job = receipt(&conn, id)?;
    if job["worker_id"] != worker {
        return Err(Error::new(
            409,
            "worker_owner_mismatch",
            "This job has not been claimed by this worker",
        ));
    }
    Ok(json!({"job":job}))
}

pub(crate) fn complete(store: &Store, id: &str, input: CompleteInput) -> Result<Value> {
    canonical_id(id)?;
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    owner(&tx, &input.worker_id, false)?;
    let job = receipt(&tx, id)?;
    if job["worker_id"] != input.worker_id {
        return Err(Error::new(
            409,
            "worker_owner_mismatch",
            "This job has not been claimed by this worker",
        ));
    }
    if job["input_revision"].as_i64() != Some(input.input_revision) {
        return Err(Error::new(
            409,
            "revision_conflict",
            "Worker completion must use the claimed revision",
        ));
    }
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
        let claimed = claim(&store, WORKER).unwrap();
        // Recreate the old job shape in this disposable fixture, including
        // non-contiguous rowids. The attachment table did not exist in v16.
        store.connection().unwrap().execute_batch(
            "DROP INDEX one_claimed_remote_worker_job;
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
        assert_eq!(claim(&store, WORKER).unwrap()["job"]["id"], second["id"]);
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
