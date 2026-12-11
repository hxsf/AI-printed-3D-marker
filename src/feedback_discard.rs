//! Explicit disposal of a new, unexported capture. No filesystem deletion.
use crate::{
    feedback, feedback_archive, feedback_budget, feedback_capture,
    store::{Error, Result, Store},
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::Deserialize;
use serde_json::{Value, json};
use uuid::Uuid;

pub(crate) const POLICY: &str = "explicit_unexported/v1";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct DiscardInput {}

fn gone() -> Error {
    Error::new(
        410,
        "feedback_capture_discarded",
        "This feedback draft was explicitly discarded",
    )
}

fn uuid(value: &str) -> Result<String> {
    Uuid::parse_str(value)
        .map(|id| id.to_string())
        .map_err(|_| Error::invalid("Expected a UUID identifier"))
}

pub(crate) fn ensure_active(conn: &Connection, sid: &str, id: &str) -> Result<()> {
    let discarded: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM feedback_capture_discards WHERE id=?1 AND session_id=?2)",
        params![id, sid],
        |row| row.get(0),
    )?;
    if discarded { Err(gone()) } else { Ok(()) }
}

pub(crate) fn check_submission(
    conn: &Connection,
    sid: &str,
    submission: &str,
    digest: &str,
) -> Result<()> {
    let prior: Option<String> = conn.query_row(
        "SELECT request_sha256 FROM feedback_capture_discards WHERE session_id=?1 AND submission_id=?2",
        params![sid, submission], |row| row.get(0)).optional()?;
    match prior {
        Some(saved) if saved == digest => Err(gone()),
        Some(_) => Err(Error::new(
            409,
            "feedback_capture_conflict",
            "Submission ID already freezes a different capture",
        )),
        None => Ok(()),
    }
}

fn receipt(sid: &str, id: &str) -> Value {
    json!({"id":id,"session_id":sid,"status":"discarded"})
}

/// Validate every same-session package before trusting its capture association.
/// A damaged stored manifest cannot masquerade as a legacy direct export.
fn ensure_unexported(conn: &Connection, sid: &str, capture: &str) -> Result<()> {
    let mut statement = conn.prepare("SELECT id FROM feedback_snapshots WHERE session_id=?1")?;
    let ids = statement
        .query_map([sid], |row| row.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for id in ids {
        let saved = feedback::receipt(conn, sid, &id)?;
        if saved["archive"]["byte_length"]
            .as_u64()
            .is_none_or(|bytes| bytes > (feedback_archive::MAX_BYTES + 64 * 1024) as u64)
        {
            return Err(Error::new(
                409,
                "feedback_archive_mismatch",
                "Cannot verify feedback export ownership",
            ));
        }
        let archive: Vec<u8> = conn.query_row(
            "SELECT archive FROM feedback_snapshots WHERE id=?1 AND session_id=?2",
            params![id, sid],
            |row| row.get(0),
        )?;
        let (manifest, _) = feedback_archive::verified_files(&saved, &archive)?;
        if let Some(origin) = manifest.get("capture") {
            let origin = origin
                .get("id")
                .and_then(Value::as_str)
                .filter(|value| Uuid::parse_str(value).is_ok())
                .ok_or_else(|| {
                    Error::new(
                        409,
                        "feedback_archive_mismatch",
                        "Cannot verify feedback export ownership",
                    )
                })?;
            if origin == capture {
                return Err(Error::new(
                    409,
                    "feedback_capture_exported",
                    "An exported feedback draft cannot be discarded",
                ));
            }
        }
    }
    Ok(())
}

pub(crate) fn discard(store: &Store, sid: &str, id: &str) -> Result<Value> {
    let sid = uuid(sid)?;
    let id = uuid(id)?;
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    if let Err(error) = ensure_active(&tx, &sid, &id) {
        if error.code == "feedback_capture_discarded" {
            return Ok(receipt(&sid, &id));
        }
        return Err(error);
    }
    // Scope before considering policy or exports: foreign IDs remain 404.
    let frozen = feedback_capture::read_capture(&tx, &sid, &id)?;
    if frozen["manifest"]["discard_policy"] != POLICY {
        return Err(Error::new(
            409,
            "feedback_capture_legacy",
            "This older immutable feedback draft does not support discard",
        ));
    }
    ensure_unexported(&tx, &sid, &id)?;
    // Full/over-budget stores may reclaim. Unknown accounting still fails closed.
    let (before, _) = feedback_budget::usage(&tx)?;
    tx.execute("INSERT INTO feedback_capture_discards(id,session_id,submission_id,request_sha256)
        SELECT id,session_id,submission_id,request_sha256 FROM feedback_captures WHERE id=?1 AND session_id=?2",
        params![id,sid])?;
    tx.execute("DELETE FROM feedback_images WHERE capture_id=?1", [&id])?;
    tx.execute(
        "DELETE FROM feedback_capture_files WHERE capture_id=?1",
        [&id],
    )?;
    if tx.execute(
        "DELETE FROM feedback_captures WHERE id=?1 AND session_id=?2",
        params![id, sid],
    )? != 1
    {
        return Err(Error::internal("Feedback discard lost its scoped capture"));
    }
    let (after, _) = feedback_budget::usage(&tx)?;
    if after >= before {
        return Err(Error::internal(
            "Feedback discard did not reclaim logical storage",
        ));
    }
    tx.commit()?;
    Ok(receipt(&sid, &id))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::snapshot::hash;

    fn fixture() -> (tempfile::TempDir, Store, String, String, String) {
        let root = tempfile::tempdir().unwrap();
        let store = Store::open(root.path().to_owned()).unwrap();
        let sid = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        let id = Uuid::new_v4().to_string();
        let submission = Uuid::new_v4().to_string();
        let manifest =
            json!({"id":id,"scope":{"session_id":sid},"discard_policy":POLICY}).to_string();
        {
            let conn = store.connection().unwrap();
            conn.execute(
                "INSERT INTO feedback_captures VALUES (?1,?2,?3,'synthetic',?4,?5)",
                params![id, sid, submission, manifest, hash(manifest.as_bytes())],
            )
            .unwrap();
            conn.execute("INSERT INTO feedback_capture_files VALUES (?1,'events.json',?2,?3,'application/json')",
                params![id,b"[]",hash(b"[]")]).unwrap();
        }
        (root, store, sid, id, submission)
    }

    #[test]
    fn full_budget_discard_is_durable_and_old_creation_cannot_revive() {
        let (root, store, sid, id, submission) = fixture();
        let before = {
            let conn = store.connection().unwrap();
            let (used, _) = feedback_budget::usage(&conn).unwrap();
            conn.execute("UPDATE feedback_budget_settings SET max_bytes=?1", [used])
                .unwrap();
            used
        };
        assert_eq!(discard(&store, &sid, &id).unwrap(), receipt(&sid, &id));
        let after = feedback_budget::usage(&store.connection().unwrap())
            .unwrap()
            .0;
        assert!(after < before);
        drop(store);
        let store = Store::open(root.path().to_owned()).unwrap();
        assert_eq!(discard(&store, &sid, &id).unwrap(), receipt(&sid, &id));
        assert_eq!(
            feedback_capture::read(&store, &sid, &id)
                .unwrap_err()
                .status,
            410
        );
        let conn = store.connection().unwrap();
        assert_eq!(feedback_budget::usage(&conn).unwrap(), (after, before));
        assert_eq!(
            check_submission(&conn, &sid, &submission, "synthetic")
                .unwrap_err()
                .status,
            410
        );
        assert_eq!(
            check_submission(&conn, &sid, &submission, "changed")
                .unwrap_err()
                .status,
            409
        );
        assert!(ensure_active(&conn, &Uuid::new_v4().to_string(), &id).is_ok());
    }

    #[test]
    fn uncommitted_disposal_rolls_back_all_rows_and_budget_on_reopen() {
        let (root, store, sid, id, _) = fixture();
        let before = feedback_budget::usage(&store.connection().unwrap()).unwrap();
        {
            let mut conn = store.connection().unwrap();
            let tx = conn
                .transaction_with_behavior(TransactionBehavior::Immediate)
                .unwrap();
            tx.execute("INSERT INTO feedback_capture_discards SELECT id,session_id,submission_id,request_sha256 FROM feedback_captures WHERE id=?1",[&id]).unwrap();
            tx.execute(
                "DELETE FROM feedback_capture_files WHERE capture_id=?1",
                [&id],
            )
            .unwrap();
            // Simulate an error before the final deletion/COMMIT, without a cleanup job.
        }
        drop(store);
        let store = Store::open(root.path().to_owned()).unwrap();
        assert!(feedback_capture::read(&store, &sid, &id).is_ok());
        let conn = store.connection().unwrap();
        assert_eq!(feedback_budget::usage(&conn).unwrap(), before);
        assert_eq!(
            conn.query_row(
                "SELECT count(*) FROM feedback_capture_files WHERE capture_id=?1",
                [id],
                |r| r.get::<_, i64>(0)
            )
            .unwrap(),
            1
        );
        assert_eq!(
            conn.query_row("SELECT count(*) FROM feedback_capture_discards", [], |r| {
                r.get::<_, i64>(0)
            })
            .unwrap(),
            0
        );
    }

    #[test]
    fn changed_export_manifest_cannot_hide_its_capture_association() {
        let (_root, store, sid, id, _) = fixture();
        let exported = Uuid::new_v4().to_string();
        let mut manifest = json!({"schema":"workbench-feedback/v1","id":exported,
            "scope":{"session_id":sid},"capture":{"id":id},"files":[]});
        let archive = feedback_archive::pack(&[(
            "manifest.json".into(),
            serde_json::to_vec(&manifest).unwrap(),
            "application/json".into(),
        )])
        .unwrap();
        manifest.as_object_mut().unwrap().remove("capture");
        {
            let conn = store.connection().unwrap();
            conn.execute(
                "INSERT INTO feedback_snapshots VALUES (?1,?2,?1,'synthetic',?3,?4,?5)",
                params![exported, sid, manifest.to_string(), archive, hash(&archive)],
            )
            .unwrap();
        }
        let before = feedback_budget::usage(&store.connection().unwrap()).unwrap();
        assert_eq!(
            discard(&store, &sid, &id).unwrap_err().code,
            "feedback_archive_mismatch"
        );
        assert!(feedback_capture::read(&store, &sid, &id).is_ok());
        assert_eq!(
            feedback_budget::usage(&store.connection().unwrap()).unwrap(),
            before
        );
    }
}
