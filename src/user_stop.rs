//! Durable user-stop receipts without changing the attempt or event schema.
use crate::{
    snapshot::hash,
    store::{Error, Result, Store, attempt, event, fence, finish_attempt, parse, session},
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

const REQUESTED: &str = "attempt_stop_requested";
const CLEANUP: &str = "attempt_stop_cleanup";
const RECOVERY_READY: &str = "attempt_stop_recovery_ready";
const RECOVERY_SCHEMA: &str = "managed-stop-recovery/v1";

#[derive(Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
struct StopRecoveryReady {
    schema: String,
    input_revision: i64,
    request_event_id: i64,
    owner: String,
    agent_container_id: String,
    daemon_id: String,
    cad_scope: String,
}

struct RecoveryEvent {
    id: i64,
    session_id: String,
    preview_id: Option<String>,
    payload: String,
}

fn full_hex_id(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|byte| byte.is_ascii_hexdigit())
}

fn daemon_id(value: &str) -> bool {
    !value.is_empty() && value.bytes().all(|byte| byte.is_ascii_graphic())
}

fn recovery_events(conn: &Connection, aid: &str) -> Result<Vec<RecoveryEvent>> {
    // Inspect the envelope too: filtering by the expected session would hide
    // an invalid row. Two records already make this single proof ambiguous.
    let mut statement = conn.prepare(
        "SELECT id,session_id,preview_id,payload FROM events WHERE attempt_id=?1 AND kind=?2 ORDER BY id LIMIT 2",
    )?;
    Ok(statement
        .query_map(params![aid, RECOVERY_READY], |row| {
            Ok(RecoveryEvent {
                id: row.get(0)?,
                session_id: row.get(1)?,
                preview_id: row.get(2)?,
                payload: row.get(3)?,
            })
        })?
        .collect::<std::result::Result<Vec<_>, _>>()?)
}

fn current_stop(conn: &Connection, aid: &str) -> Result<Value> {
    let original = attempt(conn, aid)?;
    let sid = original["session_id"].as_str().ok_or_else(Error::missing)?;
    let revision = original["input_revision"]
        .as_i64()
        .ok_or_else(Error::missing)?;
    let saved = receipt(conn, sid, aid, revision)?
        .ok_or_else(|| Error::reference("Stop recovery requires an accepted user stop"))?;
    let current = session(conn, sid)?;
    if original["state"] != "failed"
        || current["state"] != "idle"
        || current["current_attempt_id"] != aid
        || current["input_revision"].as_i64() != Some(revision)
    {
        return Err(Error::new(
            409,
            "stale_attempt",
            "Stop recovery no longer belongs to the current failed attempt",
        ));
    }
    Ok(saved)
}

fn validated_recovery(
    records: &[RecoveryEvent],
    saved: &Value,
    owner: &str,
) -> Option<StopRecoveryReady> {
    let [record] = records else {
        return None;
    };
    let proof: StopRecoveryReady = serde_json::from_str(&record.payload).ok()?;
    (saved["session_id"].as_str() == Some(record.session_id.as_str())
        && record.preview_id.is_none()
        && record.id > proof.request_event_id
        && proof.schema == RECOVERY_SCHEMA
        && Some(proof.input_revision) == saved["input_revision"].as_i64()
        && Some(proof.request_event_id) == saved["request_event_id"].as_i64()
        && full_hex_id(&proof.owner)
        && proof.owner == owner
        && full_hex_id(&proof.agent_container_id)
        && daemon_id(&proof.daemon_id)
        && proof.cad_scope == "drained")
        .then_some(proof)
}

fn receipt(conn: &Connection, sid: &str, aid: &str, revision: i64) -> Result<Option<Value>> {
    let original = attempt(conn, aid)?;
    if original["session_id"] != sid {
        return Err(Error::reference("Stop attempt must belong to this session"));
    }
    if original["input_revision"].as_i64() != Some(revision) {
        return Err(Error::new(
            409,
            "stale_attempt",
            "Stop input revision does not match the original attempt",
        ));
    }
    let request = conn
        .query_row(
            "SELECT id,payload FROM events WHERE session_id=?1 AND attempt_id=?2 AND kind=?3 ORDER BY id LIMIT 1",
            params![sid, aid, REQUESTED],
            |row| Ok((row.get::<_, i64>(0)?, parse(row.get(1)?)?)),
        )
        .optional()?;
    let Some((request_id, request)) = request else {
        return Ok(None);
    };
    if request != json!({"input_revision":revision,"reason":"user_stop"}) {
        return Err(Error::internal(
            "User stop request lost its attempt binding",
        ));
    }
    let cleanup = conn
        .query_row(
            "SELECT id,payload FROM events WHERE session_id=?1 AND attempt_id=?2 AND kind=?3 AND id>?4 ORDER BY id DESC LIMIT 1",
            params![sid, aid, CLEANUP, request_id],
            |row| Ok((row.get::<_, i64>(0)?, parse(row.get(1)?)?)),
        )
        .optional()?;
    let (cleanup_id, status) = if let Some((id, payload)) = cleanup {
        let status = payload["status"]
            .as_str()
            .filter(|status| matches!(*status, "cleaned" | "blocked"))
            .ok_or_else(|| Error::internal("Invalid persisted stop cleanup status"))?;
        (Some(id), status.to_owned())
    } else {
        (None, "pending".into())
    };
    Ok(Some(json!({
        "session_id":sid, "attempt_id":aid, "input_revision":revision,
        "status":"accepted", "cleanup":status,
        "request_event_id":request_id, "cleanup_event_id":cleanup_id,
    })))
}

impl Store {
    /// Only the trusted supervisor may attest that the socket has been dropped,
    /// launch has settled, and the closed CAD scope has drained successfully.
    /// This proof does not itself mark container cleanup complete.
    pub(crate) fn record_stop_recovery_ready(
        &self,
        aid: &str,
        owner: &str,
        agent_container_id: &str,
        daemon: &str,
    ) -> Result<()> {
        let expected_owner = hash(self.root().as_os_str().as_encoded_bytes());
        if !full_hex_id(owner)
            || owner != expected_owner
            || !full_hex_id(agent_container_id)
            || !daemon_id(daemon)
        {
            return Err(Error::reference(
                "Stop recovery requires this owner, a full container ID and a daemon ID",
            ));
        }
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let saved = current_stop(&tx, aid)?;
        let proof = StopRecoveryReady {
            schema: RECOVERY_SCHEMA.into(),
            input_revision: saved["input_revision"]
                .as_i64()
                .ok_or_else(Error::missing)?,
            request_event_id: saved["request_event_id"]
                .as_i64()
                .ok_or_else(Error::missing)?,
            owner: owner.into(),
            agent_container_id: agent_container_id.into(),
            daemon_id: daemon.into(),
            cad_scope: "drained".into(),
        };
        let records = recovery_events(&tx, aid)?;
        if !records.is_empty() {
            if validated_recovery(&records, &saved, &expected_owner).as_ref() == Some(&proof) {
                return Ok(());
            }
            return Err(Error::new(
                409,
                "stop_recovery_conflict",
                "Existing stop recovery proof is invalid or belongs to another cleanup",
            ));
        }
        event(
            &tx,
            saved["session_id"].as_str().ok_or_else(Error::missing)?,
            aid,
            None,
            RECOVERY_READY,
            serde_json::to_value(proof)?,
        )?;
        tx.commit()?;
        Ok(())
    }

    /// Missing or invalid proof never makes an unsettled stop safe to recover.
    /// SQL and existing stop-receipt errors remain errors, not absent evidence.
    pub(crate) fn stop_recovery_ready(&self, aid: &str) -> Result<Option<Value>> {
        let conn = self.connection()?;
        let saved = match current_stop(&conn, aid) {
            Ok(saved) => saved,
            Err(error) if matches!(error.code, "invalid_reference" | "stale_attempt") => {
                return Ok(None);
            }
            Err(error) => return Err(error),
        };
        let owner = hash(self.root().as_os_str().as_encoded_bytes());
        validated_recovery(&recovery_events(&conn, aid)?, &saved, &owner)
            .map(serde_json::to_value)
            .transpose()
            .map_err(Into::into)
    }

    /// A retry belongs to the original attempt, even after another attempt starts.
    pub(crate) fn stop_receipt(
        &self,
        sid: &str,
        aid: &str,
        revision: i64,
    ) -> Result<Option<Value>> {
        receipt(&*self.connection()?, sid, aid, revision)
    }

    /// Persist the write fence before the supervisor cancels or cleans any process.
    pub(crate) fn request_stop(&self, sid: &str, aid: &str, revision: i64) -> Result<Value> {
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        if let Some(saved) = receipt(&tx, sid, aid, revision)? {
            return Ok(saved);
        }
        fence(&tx, aid, revision, true)?;
        finish_attempt(&tx, aid, sid, "failed")?;
        // Stopping is explicit abandonment, not a retryable model error.
        tx.execute("DELETE FROM model_questions WHERE session_id=?1", [sid])?;
        let request = event(
            &tx,
            sid,
            aid,
            None,
            REQUESTED,
            json!({"input_revision":revision,"reason":"user_stop"}),
        )?;
        let result = json!({
            "session_id":sid, "attempt_id":aid, "input_revision":revision,
            "status":"accepted", "cleanup":"pending",
            "request_event_id":request["id"], "cleanup_event_id":null,
        });
        tx.commit()?;
        Ok(result)
    }

    /// Cleanup only annotates the stopped attempt; it cannot finish a successor.
    pub(crate) fn record_stop_cleanup(&self, aid: &str, status: &str) -> Result<()> {
        if !matches!(status, "cleaned" | "blocked") {
            return Err(Error::invalid("Stop cleanup must be cleaned or blocked"));
        }
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let original = attempt(&tx, aid)?;
        let sid = original["session_id"].as_str().ok_or_else(Error::missing)?;
        let revision = original["input_revision"]
            .as_i64()
            .ok_or_else(Error::missing)?;
        let Some(saved) = receipt(&tx, sid, aid, revision)? else {
            // The supervisor also uses this hook for ordinary completions.
            return Ok(());
        };
        if saved["cleanup"] == status || saved["cleanup"] == "cleaned" {
            return Ok(());
        }
        event(&tx, sid, aid, None, CLEANUP, json!({"status":status}))?;
        tx.commit()?;
        Ok(())
    }

    /// Restart must retain pending or failed cleanup until explicitly resolved.
    pub(crate) fn unsettled_stops(&self) -> Result<Vec<Value>> {
        let conn = self.connection()?;
        let mut statement = conn.prepare(
            "SELECT e.session_id,e.attempt_id,a.input_revision FROM events e JOIN attempts a ON a.id=e.attempt_id WHERE e.kind=?1 GROUP BY e.session_id,e.attempt_id,a.input_revision ORDER BY MIN(e.id)",
        )?;
        let attempts = statement
            .query_map([REQUESTED], |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, i64>(2)?,
                ))
            })?
            .collect::<std::result::Result<Vec<_>, _>>()?;
        let mut pending = Vec::new();
        for (sid, aid, revision) in attempts {
            if let Some(saved) = receipt(&conn, &sid, &aid, revision)?
                && saved["cleanup"] != "cleaned"
            {
                pending.push(saved);
            }
        }
        Ok(pending)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::contract::{Checkpoint, EventInput, FinishAttempt, Outcome, StartAttempt};

    fn start(store: &Store, sid: &str, revision: i64) -> String {
        store
            .start_attempt(
                sid,
                StartAttempt {
                    expected_input_revision: revision,
                    base_preview_id: None,
                    goal: "Public synthetic stop lifecycle".into(),
                },
            )
            .unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned()
    }

    fn setup() -> (tempfile::TempDir, Store, String, String) {
        let data = tempfile::tempdir().unwrap();
        let store = Store::open(data.path().into()).unwrap();
        let sid = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        let aid = start(&store, &sid, 0);
        (data, store, sid, aid)
    }

    fn counts(store: &Store, sid: &str, kind: &str) -> usize {
        store
            .events(sid, 0)
            .unwrap()
            .iter()
            .filter(|row| row["kind"] == kind)
            .count()
    }

    const CONTAINER: &str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
    const DAEMON: &str = "8c1ef56b-eaa6-4dc4-9bee-95351cb7567d";

    fn owner(store: &Store) -> String {
        hash(store.root().as_os_str().as_encoded_bytes())
    }

    fn ready(store: &Store, aid: &str) {
        store
            .record_stop_recovery_ready(aid, &owner(store), CONTAINER, DAEMON)
            .unwrap();
    }

    #[test]
    fn recovery_proof_is_single_durable_and_does_not_claim_cleanup() {
        let (data, store, sid, aid) = setup();
        let stopped = store.request_stop(&sid, &aid, 1).unwrap();
        let original = store.attempt(&aid).unwrap();
        let session = store.session(&sid).unwrap();
        ready(&store, &aid);
        let proof = store.stop_recovery_ready(&aid).unwrap().unwrap();
        assert_eq!(
            proof,
            json!({
                "schema":RECOVERY_SCHEMA, "input_revision":1,
                "request_event_id":stopped["request_event_id"], "owner":owner(&store),
                "agent_container_id":CONTAINER, "daemon_id":DAEMON, "cad_scope":"drained",
            })
        );
        let events = store.events(&sid, 0).unwrap();
        ready(&store, &aid);
        assert_eq!(store.events(&sid, 0).unwrap(), events);
        assert_eq!(counts(&store, &sid, RECOVERY_READY), 1);
        assert_eq!(
            store.stop_receipt(&sid, &aid, 1).unwrap(),
            Some(stopped.clone())
        );
        assert_eq!(store.unsettled_stops().unwrap(), vec![stopped]);
        assert_eq!(store.attempt(&aid).unwrap(), original);
        assert_eq!(store.session(&sid).unwrap(), session);
        assert!(store.previews(&sid).unwrap().is_empty());
        drop(store);
        let reopened = Store::open(data.path().into()).unwrap();
        assert_eq!(reopened.stop_recovery_ready(&aid).unwrap(), Some(proof));
        ready(&reopened, &aid);
        assert_eq!(reopened.events(&sid, 0).unwrap(), events);
    }

    #[test]
    fn recovery_requires_explicit_stop_and_owned_full_container_identity() {
        let (_data, store, sid, aid) = setup();
        assert!(store.stop_recovery_ready(&aid).unwrap().is_none());
        assert_eq!(
            store
                .record_stop_recovery_ready(&aid, &owner(&store), CONTAINER, DAEMON)
                .unwrap_err()
                .code,
            "invalid_reference"
        );
        store.request_stop(&sid, &aid, 1).unwrap();
        assert!(store.stop_recovery_ready(&aid).unwrap().is_none());
        store.record_stop_cleanup(&aid, "blocked").unwrap();
        assert!(store.stop_recovery_ready(&aid).unwrap().is_none());
        let events = store.events(&sid, 0).unwrap();
        for (candidate_owner, container, daemon) in [
            ("f".repeat(64), CONTAINER, DAEMON),
            (owner(&store), "marker-agent-untrusted-name", DAEMON),
            (owner(&store), &CONTAINER[..12], DAEMON),
            (owner(&store), CONTAINER, ""),
            (owner(&store), CONTAINER, "daemon\nother"),
        ] {
            assert_eq!(
                store
                    .record_stop_recovery_ready(&aid, &candidate_owner, container, daemon)
                    .unwrap_err()
                    .code,
                "invalid_reference"
            );
        }
        assert_eq!(store.events(&sid, 0).unwrap(), events);
        // Docker daemon IDs need not be hashes: old colon-delimited IDs remain valid.
        store
            .record_stop_recovery_ready(&aid, &owner(&store), CONTAINER, "ABCD:EFGH:1234")
            .unwrap();
        let proof = store.stop_recovery_ready(&aid).unwrap().unwrap();
        assert_eq!(proof["daemon_id"], "ABCD:EFGH:1234");
        let events = store.events(&sid, 0).unwrap();
        assert_eq!(
            store
                .record_stop_recovery_ready(&aid, &owner(&store), CONTAINER, DAEMON)
                .unwrap_err()
                .code,
            "stop_recovery_conflict"
        );
        assert_eq!(
            store
                .record_stop_recovery_ready(&aid, &owner(&store), &"a".repeat(64), "ABCD:EFGH:1234")
                .unwrap_err()
                .code,
            "stop_recovery_conflict"
        );
        assert_eq!(store.events(&sid, 0).unwrap(), events);
    }

    #[test]
    fn malformed_or_misbound_recovery_payload_cannot_be_repaired_by_replay() {
        let (_data, store, sid, aid) = setup();
        store.request_stop(&sid, &aid, 1).unwrap();
        ready(&store, &aid);
        let valid = store.stop_recovery_ready(&aid).unwrap().unwrap();
        let mut malformed = vec!["{".to_owned(), "null".to_owned()];
        for field in valid.as_object().unwrap().keys() {
            let mut missing = valid.clone();
            missing.as_object_mut().unwrap().remove(field);
            malformed.push(missing.to_string());
        }
        for (field, replacement) in [
            ("schema", json!("managed-stop-recovery/v2")),
            ("input_revision", json!(2)),
            ("request_event_id", json!(999999)),
            ("owner", json!("f".repeat(64))),
            ("agent_container_id", json!("short-id")),
            ("daemon_id", json!("")),
            ("daemon_id", json!("line\nbreak")),
            ("cad_scope", json!("closing")),
            ("extra", json!(true)),
        ] {
            let mut changed = valid.clone();
            changed[field] = replacement;
            malformed.push(changed.to_string());
        }
        for payload in malformed {
            store
                .connection()
                .unwrap()
                .execute(
                    "UPDATE events SET payload=?1 WHERE attempt_id=?2 AND kind=?3",
                    params![payload, aid, RECOVERY_READY],
                )
                .unwrap();
            assert!(store.stop_recovery_ready(&aid).unwrap().is_none());
            assert_eq!(
                store
                    .record_stop_recovery_ready(&aid, &owner(&store), CONTAINER, DAEMON)
                    .unwrap_err()
                    .code,
                "stop_recovery_conflict"
            );
            let count: i64 = store
                .connection()
                .unwrap()
                .query_row(
                    "SELECT COUNT(*) FROM events WHERE attempt_id=?1 AND kind=?2",
                    params![aid, RECOVERY_READY],
                    |row| row.get(0),
                )
                .unwrap();
            assert_eq!(count, 1);
        }
    }

    #[test]
    fn recovery_rejects_duplicate_or_misbound_event_envelopes() {
        for corruption in ["session", "order", "preview", "duplicate"] {
            let (_data, store, sid, aid) = setup();
            store.request_stop(&sid, &aid, 1).unwrap();
            ready(&store, &aid);
            let proof = store.stop_recovery_ready(&aid).unwrap().unwrap();
            let other = store.create_session().unwrap()["id"]
                .as_str()
                .unwrap()
                .to_owned();
            {
                let conn = store.connection().unwrap();
                match corruption {
                    "session" => {
                        conn.execute(
                            "UPDATE events SET session_id=?1 WHERE attempt_id=?2 AND kind=?3",
                            params![other, aid, RECOVERY_READY],
                        )
                        .unwrap();
                    }
                    "order" => {
                        conn.execute(
                            "UPDATE events SET id=-1 WHERE attempt_id=?1 AND kind=?2",
                            params![aid, RECOVERY_READY],
                        )
                        .unwrap();
                    }
                    "preview" => {
                        // Storage-only envelope fixture; it is never a CAD archive.
                        conn.execute("INSERT INTO previews(id,session_id,attempt_id,input_revision,source_python,parameters,geometry_refs,stl,sha256) VALUES ('synthetic-preview',?1,?2,1,'pass','{}','[]',X'00','synthetic')",
                            params![sid, aid]).unwrap();
                        conn.execute("UPDATE events SET preview_id='synthetic-preview' WHERE attempt_id=?1 AND kind=?2",
                            params![aid, RECOVERY_READY]).unwrap();
                    }
                    "duplicate" => {
                        event(&conn, &sid, &aid, None, RECOVERY_READY, proof).unwrap();
                    }
                    _ => unreachable!(),
                }
            }
            assert!(
                store.stop_recovery_ready(&aid).unwrap().is_none(),
                "{corruption}"
            );
            assert_eq!(
                store
                    .record_stop_recovery_ready(&aid, &owner(&store), CONTAINER, DAEMON)
                    .unwrap_err()
                    .code,
                "stop_recovery_conflict"
            );
        }
    }

    #[test]
    fn recovery_proof_never_applies_to_a_successor_or_another_session() {
        let (_data, store, sid, aid) = setup();
        store.request_stop(&sid, &aid, 1).unwrap();
        ready(&store, &aid);
        let successor = start(&store, &sid, 1);
        let other = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        let other_attempt = start(&store, &other, 0);
        let snapshots = (
            store.session(&sid).unwrap(),
            store.session(&other).unwrap(),
            store.attempt(&successor).unwrap(),
            store.attempt(&other_attempt).unwrap(),
        );
        let events = (
            store.events(&sid, 0).unwrap(),
            store.events(&other, 0).unwrap(),
        );
        assert!(store.stop_recovery_ready(&aid).unwrap().is_none());
        assert!(store.stop_recovery_ready(&successor).unwrap().is_none());
        assert!(store.stop_recovery_ready(&other_attempt).unwrap().is_none());
        assert_eq!(
            store
                .record_stop_recovery_ready(&aid, &owner(&store), CONTAINER, DAEMON)
                .unwrap_err()
                .code,
            "stale_attempt"
        );
        assert_eq!(store.session(&sid).unwrap(), snapshots.0);
        assert_eq!(store.session(&other).unwrap(), snapshots.1);
        assert_eq!(store.attempt(&successor).unwrap(), snapshots.2);
        assert_eq!(store.attempt(&other_attempt).unwrap(), snapshots.3);
        assert_eq!(store.events(&sid, 0).unwrap(), events.0);
        assert_eq!(store.events(&other, 0).unwrap(), events.1);
    }

    #[test]
    fn recovery_requires_failed_attempt_and_current_session_revision() {
        for corruption in ["attempt", "revision", "state"] {
            let (_data, store, sid, aid) = setup();
            store.request_stop(&sid, &aid, 1).unwrap();
            ready(&store, &aid);
            {
                let conn = store.connection().unwrap();
                match corruption {
                    "attempt" => {
                        conn.execute("UPDATE attempts SET state='completed' WHERE id=?1", [&aid])
                            .unwrap();
                    }
                    "revision" => {
                        conn.execute("UPDATE sessions SET input_revision=2 WHERE id=?1", [&sid])
                            .unwrap();
                    }
                    "state" => {
                        conn.execute("UPDATE sessions SET state='running' WHERE id=?1", [&sid])
                            .unwrap();
                    }
                    _ => unreachable!(),
                }
            }
            assert!(store.stop_recovery_ready(&aid).unwrap().is_none());
            assert_eq!(
                store
                    .record_stop_recovery_ready(&aid, &owner(&store), CONTAINER, DAEMON)
                    .unwrap_err()
                    .code,
                "stale_attempt"
            );
        }
    }

    #[test]
    fn accepted_stop_is_durable_idempotent_and_fences_late_writes() {
        let (_data, store, sid, aid) = setup();
        store
            .checkpoint(
                &aid,
                Checkpoint {
                    input_revision: 1,
                    checkpoint: json!({"step":"synthetic"}),
                },
            )
            .unwrap();
        let before = store.attempt(&aid).unwrap();
        let first = store.request_stop(&sid, &aid, 1).unwrap();
        assert_eq!(first["status"], "accepted");
        assert_eq!(first["cleanup"], "pending");
        assert!(first["request_event_id"].as_i64().is_some());
        assert!(first["cleanup_event_id"].is_null());
        let stopped = store.attempt(&aid).unwrap();
        assert_eq!(stopped["state"], "failed");
        assert_eq!(stopped["checkpoint"], before["checkpoint"]);
        let session = store.session(&sid).unwrap();
        assert_eq!(session["state"], "idle");
        assert_eq!(session["current_attempt_id"], aid);
        assert_eq!(session["input_revision"], 1);
        let events = store.events(&sid, 0).unwrap();
        assert_eq!(store.request_stop(&sid, &aid, 1).unwrap(), first);
        assert_eq!(store.stop_receipt(&sid, &aid, 1).unwrap(), Some(first));
        assert_eq!(store.events(&sid, 0).unwrap(), events);
        assert_eq!(counts(&store, &sid, REQUESTED), 1);
        assert_eq!(counts(&store, &sid, "attempt_finished"), 1);
        for error in [
            store
                .append_event(
                    &aid,
                    EventInput {
                        input_revision: 1,
                        stage: None,
                        message: "Late progress".into(),
                        clarification: None,
                        preview_id: None,
                        source_tool: None,
                        tool_timing: None,
                    },
                )
                .unwrap_err(),
            store
                .checkpoint(
                    &aid,
                    Checkpoint {
                        input_revision: 1,
                        checkpoint: json!({"step":"late"}),
                    },
                )
                .unwrap_err(),
            store
                .finish(
                    &aid,
                    FinishAttempt {
                        input_revision: 1,
                        outcome: Outcome::Completed,
                    },
                )
                .unwrap_err(),
        ] {
            assert_eq!((error.status, error.code), (409, "stale_attempt"));
        }
        assert_eq!(store.events(&sid, 0).unwrap(), events);
    }

    #[test]
    fn receipt_requires_original_session_and_revision_but_not_current_attempt() {
        let (_data, store, sid, aid) = setup();
        let other = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        assert!(store.stop_receipt(&sid, &aid, 1).unwrap().is_none());
        for stopped in [false, true] {
            if stopped {
                store.request_stop(&sid, &aid, 1).unwrap();
            }
            for error in [
                store.stop_receipt(&other, &aid, 1).unwrap_err(),
                store.request_stop(&other, &aid, 1).unwrap_err(),
            ] {
                assert_eq!((error.status, error.code), (422, "invalid_reference"));
            }
            for error in [
                store.stop_receipt(&sid, &aid, 2).unwrap_err(),
                store.request_stop(&sid, &aid, 2).unwrap_err(),
            ] {
                assert_eq!((error.status, error.code), (409, "stale_attempt"));
            }
        }
        let saved = store.stop_receipt(&sid, &aid, 1).unwrap().unwrap();
        let next = start(&store, &sid, 1);
        let session = store.session(&sid).unwrap();
        let events = store.events(&sid, 0).unwrap();
        assert_eq!(store.request_stop(&sid, &aid, 1).unwrap(), saved);
        assert_eq!(store.session(&sid).unwrap(), session);
        assert_eq!(store.attempt(&next).unwrap()["state"], "running");
        assert_eq!(store.events(&sid, 0).unwrap(), events);
    }

    #[test]
    fn normal_completion_wins_stop_race_without_creating_a_receipt() {
        let (_data, store, sid, aid) = setup();
        store
            .finish(
                &aid,
                FinishAttempt {
                    input_revision: 1,
                    outcome: Outcome::Completed,
                },
            )
            .unwrap();
        let events = store.events(&sid, 0).unwrap();
        let error = store.request_stop(&sid, &aid, 1).unwrap_err();
        assert_eq!((error.status, error.code), (409, "stale_attempt"));
        assert!(store.stop_receipt(&sid, &aid, 1).unwrap().is_none());
        store.record_stop_cleanup(&aid, "cleaned").unwrap();
        store.record_stop_cleanup(&aid, "blocked").unwrap();
        assert_eq!(store.events(&sid, 0).unwrap(), events);
        assert_eq!(store.attempt(&aid).unwrap()["state"], "completed");
    }

    #[test]
    fn superseded_attempt_cannot_stop_its_successor() {
        let (_data, store, sid, aid) = setup();
        let next = start(&store, &sid, 1);
        let session = store.session(&sid).unwrap();
        let events = store.events(&sid, 0).unwrap();
        let error = store.request_stop(&sid, &aid, 1).unwrap_err();
        assert_eq!((error.status, error.code), (409, "stale_attempt"));
        assert_eq!(store.session(&sid).unwrap(), session);
        assert_eq!(store.attempt(&next).unwrap()["state"], "running");
        assert_eq!(store.events(&sid, 0).unwrap(), events);
    }

    #[test]
    fn cleanup_is_monotonic_and_does_not_touch_new_or_other_attempts() {
        let (_data, store, sid, aid) = setup();
        let saved = store.request_stop(&sid, &aid, 1).unwrap();
        let next = start(&store, &sid, 1);
        let other = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        let other_attempt = start(&store, &other, 0);
        let sessions = (store.session(&sid).unwrap(), store.session(&other).unwrap());
        let other_events = store.events(&other, 0).unwrap();
        store
            .record_stop_cleanup(&other_attempt, "blocked")
            .unwrap();
        store.record_stop_cleanup(&aid, "blocked").unwrap();
        let blocked = store.stop_receipt(&sid, &aid, 1).unwrap().unwrap();
        assert_eq!(blocked["request_event_id"], saved["request_event_id"]);
        assert_eq!(blocked["cleanup"], "blocked");
        assert!(
            blocked["cleanup_event_id"].as_i64().unwrap()
                > saved["request_event_id"].as_i64().unwrap()
        );
        store.record_stop_cleanup(&aid, "blocked").unwrap();
        assert_eq!(counts(&store, &sid, CLEANUP), 1);
        store.record_stop_cleanup(&aid, "cleaned").unwrap();
        let cleaned = store.stop_receipt(&sid, &aid, 1).unwrap().unwrap();
        assert_eq!(cleaned["cleanup"], "cleaned");
        assert!(
            cleaned["cleanup_event_id"].as_i64().unwrap()
                > blocked["cleanup_event_id"].as_i64().unwrap()
        );
        store.record_stop_cleanup(&aid, "cleaned").unwrap();
        store.record_stop_cleanup(&aid, "blocked").unwrap();
        assert_eq!(store.request_stop(&sid, &aid, 1).unwrap(), cleaned);
        assert_eq!(counts(&store, &sid, REQUESTED), 1);
        assert_eq!(counts(&store, &sid, CLEANUP), 2);
        assert_eq!(
            store.record_stop_cleanup(&aid, "pending").unwrap_err().code,
            "bad_input"
        );
        assert_eq!(store.session(&sid).unwrap(), sessions.0);
        assert_eq!(store.session(&other).unwrap(), sessions.1);
        assert_eq!(store.attempt(&next).unwrap()["state"], "running");
        assert_eq!(store.attempt(&other_attempt).unwrap()["state"], "running");
        assert_eq!(store.events(&other, 0).unwrap(), other_events);
    }

    #[test]
    fn reopen_preserves_receipts_and_lists_only_unsettled_cleanup() {
        let (data, store, sid, aid) = setup();
        let pending = store.request_stop(&sid, &aid, 1).unwrap();
        let mut receipts = vec![pending];
        for status in ["blocked", "cleaned"] {
            let session = store.create_session().unwrap()["id"]
                .as_str()
                .unwrap()
                .to_owned();
            let attempt = start(&store, &session, 0);
            store.request_stop(&session, &attempt, 1).unwrap();
            store.record_stop_cleanup(&attempt, status).unwrap();
            receipts.push(store.stop_receipt(&session, &attempt, 1).unwrap().unwrap());
        }
        assert_eq!(store.unsettled_stops().unwrap(), receipts[..2]);
        drop(store);
        let reopened = Store::open(data.path().into()).unwrap();
        assert_eq!(reopened.unsettled_stops().unwrap(), receipts[..2]);
        for expected in receipts {
            let session = expected["session_id"].as_str().unwrap();
            let attempt = expected["attempt_id"].as_str().unwrap();
            assert_eq!(
                reopened.stop_receipt(session, attempt, 1).unwrap(),
                Some(expected.clone())
            );
            let events = reopened.events(session, 0).unwrap();
            assert_eq!(
                reopened.request_stop(session, attempt, 1).unwrap(),
                expected
            );
            assert_eq!(reopened.events(session, 0).unwrap(), events);
        }
    }
}
