//! Bounded records of explicit HTTP action reports, not browser telemetry.
use crate::{
    feedback_budget,
    snapshot::hash,
    store::{Error, Result, Store},
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use uuid::Uuid;

const MAX_RECORDS: i64 = 200;
const MAX_BYTES: i64 = 65_536;
const ORIGIN: &str = "explicit_http_record";

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ActionInput {
    pub(crate) submission_id: String,
    pub(crate) action: Action,
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Action {
    PreviewOpened {
        preview_id: String,
    },
    SlicePlateOpened {
        preview_id: String,
        slice_id: String,
        plate: u32,
    },
    Compared {
        before_preview_id: String,
        after_preview_id: String,
    },
    AnnotationSelected {
        annotation_id: String,
    },
    MessageSent {
        message_id: i64,
    },
    EventInspected {
        event_id: i64,
    },
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Record {
    sequence: i64,
    session_id: String,
    submission_id: String,
    action: Action,
    recorded_at: String,
    origin: String,
}

fn require_session(conn: &Connection, sid: &str) -> Result<()> {
    let exists: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM sessions WHERE id=?1)",
        [sid],
        |row| row.get(0),
    )?;
    if !exists {
        return Err(Error::missing());
    }
    Ok(())
}

fn object_uuid(id: &str) -> Result<()> {
    Uuid::parse_str(id)
        .map(|_| ())
        .map_err(|_| Error::reference("Action object IDs must be UUIDs"))
}

fn preview_owned(conn: &Connection, sid: &str, id: &str) -> Result<bool> {
    object_uuid(id)?;
    Ok(conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM previews WHERE id=?1 AND session_id=?2)",
        params![id, sid],
        |row| row.get(0),
    )?)
}

fn validate_action(conn: &Connection, sid: &str, action: &Action) -> Result<()> {
    let owned = match action {
        Action::PreviewOpened { preview_id } => preview_owned(conn, sid, preview_id)?,
        Action::SlicePlateOpened {
            preview_id,
            slice_id,
            plate,
        } => {
            object_uuid(preview_id)?;
            object_uuid(slice_id)?;
            // Resolve only this immutable archive, including the approved model,
            // receipt, actual plate and asset hashes; never select a latest slice.
            crate::slicing::feedback_plate(conn, sid, preview_id, slice_id, *plate)?;
            true
        }
        Action::Compared {
            before_preview_id,
            after_preview_id,
        } => {
            preview_owned(conn, sid, before_preview_id)?
                && preview_owned(conn, sid, after_preview_id)?
        }
        Action::AnnotationSelected { annotation_id } => {
            object_uuid(annotation_id)?;
            conn.query_row(
                "SELECT EXISTS(SELECT 1 FROM annotations a JOIN previews p ON p.id=a.preview_id WHERE a.id=?1 AND p.session_id=?2)",
                params![annotation_id, sid], |row| row.get(0),
            )?
        }
        Action::MessageSent { message_id } => conn.query_row(
            "SELECT EXISTS(SELECT 1 FROM conversation_messages WHERE id=?1 AND session_id=?2)",
            params![message_id, sid], |row| row.get(0),
        )?,
        Action::EventInspected { event_id } => conn.query_row(
            "SELECT EXISTS(SELECT 1 FROM events e JOIN attempts a ON a.id=e.attempt_id WHERE e.id=?1 AND e.session_id=?2 AND a.session_id=?2)",
            params![event_id, sid], |row| row.get(0),
        )?,
    };
    if !owned {
        return Err(Error::reference(
            "Action references must belong to this session",
        ));
    }
    Ok(())
}

fn checked_record(
    sid: &str,
    sequence: i64,
    submission: &str,
    encoded: &str,
    byte_length: i64,
) -> Result<Value> {
    let record: Record = serde_json::from_str(encoded)?;
    if record.sequence != sequence
        || record.session_id != sid
        || record.submission_id != submission
        || record.origin != ORIGIN
        || byte_length < 0
        || usize::try_from(byte_length).ok() != Some(encoded.len())
    {
        return Err(Error::internal(
            "Feedback action record lost its storage binding",
        ));
    }
    Ok(serde_json::to_value(record)?)
}

fn trim(conn: &Connection) -> Result<()> {
    let (mut count, mut bytes): (i64, i64) = conn.query_row(
        "SELECT COUNT(*),COALESCE(SUM(byte_length),0) FROM feedback_actions",
        [],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    while count > MAX_RECORDS || bytes > MAX_BYTES {
        let (sequence, sid, size): (i64, String, i64) = conn.query_row(
            "SELECT sequence,session_id,byte_length FROM feedback_actions ORDER BY sequence LIMIT 1",
            [], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )?;
        conn.execute("DELETE FROM feedback_actions WHERE sequence=?1", [sequence])?;
        conn.execute(
            "INSERT INTO feedback_action_stats(session_id,evicted_count,evicted_bytes) VALUES (?1,1,?2)
             ON CONFLICT(session_id) DO UPDATE SET evicted_count=evicted_count+1,evicted_bytes=evicted_bytes+excluded.evicted_bytes",
            params![sid, size],
        )?;
        count -= 1;
        bytes -= size;
    }
    Ok(())
}

pub(crate) fn append(store: &Store, sid: &str, mut input: ActionInput) -> Result<(bool, Value)> {
    input.submission_id = Uuid::parse_str(&input.submission_id)
        .map_err(|_| Error::invalid("submission_id must be a UUID"))?
        .to_string();
    let digest = hash(&serde_json::to_vec(&input)?);
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    require_session(&tx, sid)?;
    let previous = tx.query_row(
        "SELECT sequence,request_sha256,record,byte_length FROM feedback_actions WHERE session_id=?1 AND submission_id=?2",
        params![sid, input.submission_id],
        |row| Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?, row.get::<_, String>(2)?, row.get::<_, i64>(3)?)),
    ).optional()?;
    if let Some((sequence, previous_digest, record, size)) = previous {
        if previous_digest != digest {
            return Err(Error::new(
                409,
                "action_submission_conflict",
                "Submission ID already belongs to another action",
            ));
        }
        return Ok((
            false,
            checked_record(sid, sequence, &input.submission_id, &record, size)?,
        ));
    }
    validate_action(&tx, sid, &input.action)?;
    feedback_budget::reserve(&tx, 0)?;
    let recorded_at: String =
        tx.query_row("SELECT strftime('%Y-%m-%dT%H:%M:%fZ','now')", [], |row| {
            row.get(0)
        })?;
    // Reserve the SQLite sequence before encoding it into the immutable record.
    // This placeholder is never visible outside the insertion transaction.
    tx.execute(
        "INSERT INTO feedback_actions(session_id,submission_id,request_sha256,record,byte_length) VALUES (?1,?2,?3,'{}',2)",
        params![sid, input.submission_id, digest],
    )?;
    let record = Record {
        sequence: tx.last_insert_rowid(),
        session_id: sid.into(),
        submission_id: input.submission_id,
        action: input.action,
        recorded_at,
        origin: ORIGIN.into(),
    };
    let encoded = serde_json::to_string(&record)?;
    if encoded.len() > MAX_BYTES as usize {
        return Err(Error::invalid("Feedback action exceeds its storage limit"));
    }
    tx.execute(
        "UPDATE feedback_actions SET record=?1,byte_length=?2 WHERE sequence=?3",
        params![encoded, encoded.len() as i64, record.sequence],
    )?;
    trim(&tx)?;
    // Include the ring's final rows and per-session eviction stats. A rejection
    // rolls back the insertion, trimming, stats and sequence in this transaction.
    feedback_budget::reserve(&tx, 0)?;
    let result = serde_json::to_value(record)?;
    tx.commit()?;
    Ok((true, result))
}

/// The caller supplies its read/write transaction so exported context is coherent.
pub(crate) fn snapshot(conn: &Connection, sid: &str) -> Result<Value> {
    require_session(conn, sid)?;
    let mut statement = conn.prepare(
        "SELECT sequence,submission_id,record,byte_length FROM feedback_actions WHERE session_id=?1 ORDER BY sequence",
    )?;
    let rows = statement
        .query_map([sid], |row| {
            Ok((
                row.get::<_, i64>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, i64>(3)?,
            ))
        })?
        .collect::<std::result::Result<Vec<_>, _>>()?;
    let mut records = Vec::with_capacity(rows.len());
    let mut retained_bytes = 0_i64;
    for (sequence, submission, record, size) in rows {
        records.push(checked_record(sid, sequence, &submission, &record, size)?);
        retained_bytes += size;
    }
    let (evicted_count, evicted_bytes): (i64, i64) = conn
        .query_row(
            "SELECT evicted_count,evicted_bytes FROM feedback_action_stats WHERE session_id=?1",
            [sid],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?
        .unwrap_or((0, 0));
    Ok(json!({
        "schema":"feedback-actions/v1", "session_id":sid,
        "retained_count":records.len(), "retained_bytes":retained_bytes, "records":records,
        "evicted_count":evicted_count, "evicted_bytes":evicted_bytes,
        "limits":{"scope":"api_data_store","max_records":MAX_RECORDS,"max_bytes":MAX_BYTES},
    }))
}

pub(crate) fn list(store: &Store, sid: &str) -> Result<Value> {
    let mut conn = store.connection()?;
    let tx = conn.transaction()?;
    let result = snapshot(&tx, sid)?;
    tx.commit()?;
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::contract::StartAttempt;

    struct Objects {
        sid: String,
        preview: String,
        other_preview: String,
        annotation: String,
        message: i64,
        event: i64,
    }

    fn objects(store: &Store) -> Objects {
        let sid = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        let attempt = store
            .start_attempt(
                &sid,
                StartAttempt {
                    expected_input_revision: 0,
                    base_preview_id: None,
                    goal: "Synthetic action ownership fixture".into(),
                },
            )
            .unwrap();
        let preview = Uuid::new_v4().to_string();
        let other_preview = Uuid::new_v4().to_string();
        let annotation = Uuid::new_v4().to_string();
        let event = store.events(&sid, 0).unwrap()[0]["id"].as_i64().unwrap();
        let conn = store.connection().unwrap();
        // Storage-only IDs exercise ownership; these are not CAD archive fixtures.
        for id in [&preview, &other_preview] {
            conn.execute("INSERT INTO previews(id,session_id,attempt_id,input_revision,source_python,parameters,geometry_refs,stl,sha256) VALUES (?1,?2,?3,1,'public synthetic fixture','{}','[]',X'00','fixture')",
                params![id, sid, attempt["id"].as_str()]).unwrap();
        }
        conn.execute("INSERT INTO annotations(id,preview_id,reference,text) VALUES (?1,?2,'{}','public fixture')",
            params![annotation, preview]).unwrap();
        conn.execute("INSERT INTO conversation_messages(session_id,submission_id,request_sha256,text,attachments) VALUES (?1,?2,'fixture','public fixture','[]')",
            params![sid, Uuid::new_v4().to_string()]).unwrap();
        let message = conn.last_insert_rowid();
        Objects {
            sid,
            preview,
            other_preview,
            annotation,
            message,
            event,
        }
    }

    fn request(action: Action) -> ActionInput {
        ActionInput {
            submission_id: Uuid::new_v4().to_string(),
            action,
        }
    }

    fn setup() -> (tempfile::TempDir, Store) {
        let root = tempfile::tempdir().unwrap();
        let store = Store::open(root.path().into()).unwrap();
        (root, store)
    }

    fn sliced_objects(store: &Store) -> (Objects, String, String) {
        let mut local = objects(store);
        let conn = store.connection().unwrap();
        let attempt: String = conn
            .query_row(
                "SELECT attempt_id FROM previews WHERE id=?1",
                [&local.preview],
                |row| row.get(0),
            )
            .unwrap();
        local.preview = Uuid::new_v4().to_string();
        // Storage-only archive bytes exercise the real receipt/ownership checks;
        // this fixture neither builds CAD nor claims a slicer execution.
        let stl = b"synthetic model archive bytes";
        let identity = json!({"preview_id":local.preview,"model_uid":local.sid});
        let manifest = serde_json::to_vec(&json!({"identity":identity})).unwrap();
        conn.execute("INSERT INTO previews(id,session_id,attempt_id,input_revision,source_python,parameters,geometry_refs,stl,sha256) VALUES (?1,?2,?3,1,'synthetic source','{}','[]',?4,?5)",
            params![local.preview, local.sid, attempt, stl.as_slice(), hash(stl)]).unwrap();
        conn.execute("INSERT INTO preview_snapshots(preview_id,cad_identity,manifest_sha256) VALUES (?1,?2,?3)",
            params![local.preview, identity.to_string(), hash(&manifest)]).unwrap();
        conn.execute("INSERT INTO snapshot_artifacts(preview_id,name,content,sha256,media_type) VALUES (?1,'manifest.json',?2,?3,'application/json')",
            params![local.preview, manifest, hash(&manifest)]).unwrap();
        let approval_id = Uuid::new_v4().to_string();
        let approval = json!({"id":approval_id,"preview_id":local.preview,"manifest_sha256":hash(&manifest),"model_stl_sha256":hash(stl)});
        conn.execute("INSERT INTO model_approvals(id,preview_id,manifest_sha256,model_stl_sha256) VALUES (?1,?2,?3,?4)",
            params![approval_id, local.preview, hash(&manifest), hash(stl)]).unwrap();
        let plan = json!({"plates":[{"center_mm":[100.0,110.0],"orientation":"upright"},{"center_mm":[104.0,130.0],"orientation":"flipped_x"}],"enable_support":true});
        let slice_id = Uuid::new_v4().to_string();
        let later_slice = Uuid::new_v4().to_string();
        for id in [&slice_id, &later_slice] {
            conn.execute(
                "INSERT INTO slice_jobs(id,approval_id,plan) VALUES (?1,?2,?3)",
                params![id, approval_id, plan.to_string()],
            )
            .unwrap();
        }
        let job = json!({"slice_id":slice_id,"approval":approval,"plan":plan});
        let mut files = std::collections::BTreeMap::<String, Vec<u8>>::new();
        for name in [
            "machine.json",
            "process.json",
            "filament.json",
            "effective-config.json",
            "preset-sources.json",
        ] {
            files.insert(name.into(), b"{}".to_vec());
        }
        files.insert(
            "input.3mf".into(),
            b"synthetic input project bytes".to_vec(),
        );
        files.insert(
            "sliced.3mf".into(),
            b"synthetic output project bytes".to_vec(),
        );
        let input_hashes = [
            "machine.json",
            "process.json",
            "filament.json",
            "input.3mf",
            "preset-sources.json",
        ]
        .into_iter()
        .map(|name| (name.to_owned(), json!(hash(&files[name]))))
        .collect::<serde_json::Map<_, _>>();
        let mut observations = Vec::new();
        for (index, planned) in plan["plates"].as_array().unwrap().iter().enumerate() {
            let number = index + 1;
            let placement = json!({"plate":number,"center_mm":planned["center_mm"],"orientation":planned["orientation"]});
            let input = json!({"slice_id":slice_id,"approval":approval,"input_sha256":input_hashes,"placement":placement});
            files.insert(
                format!("plate_{number}-input.json"),
                serde_json::to_vec(&input).unwrap(),
            );
            files.insert(
                format!("plate_{number}.json"),
                serde_json::to_vec(&placement).unwrap(),
            );
            files.insert(
                format!("plate_{number}.gcode"),
                format!("synthetic plate {number} bytes").into_bytes(),
            );
            let mut observed = placement;
            observed["gcode_artifact"] = json!(format!("plate_{number}.gcode"));
            observed["input_artifact"] = json!(format!("plate_{number}-input.json"));
            observed["placement_artifact"] = json!(format!("plate_{number}.json"));
            observations.push(observed);
        }
        let artifacts = files
            .iter()
            .map(|(name, bytes)| {
                (
                    name.clone(),
                    json!({"byte_length":bytes.len(),"sha256":hash(bytes)}),
                )
            })
            .collect::<serde_json::Map<_, _>>();
        let receipt = serde_json::to_vec(&json!({"schema_version":1,"job":job,"slicer_observations":{"plates":observations},"artifacts":artifacts})).unwrap();
        files.insert("receipt.json".into(), receipt.clone());
        for (name, bytes) in files {
            conn.execute(
                "INSERT INTO slice_artifacts(slice_id,name,content,sha256) VALUES (?1,?2,?3,?4)",
                params![slice_id, name, bytes, hash(&bytes)],
            )
            .unwrap();
        }
        conn.execute(
            "UPDATE slice_jobs SET state='ready',receipt_sha256=?2 WHERE id=?1",
            params![slice_id, hash(&receipt)],
        )
        .unwrap();
        (local, slice_id, later_slice)
    }

    #[test]
    fn slice_plate_opened_keeps_exact_archive_identity_and_submission() {
        let (root, store) = setup();
        let (local, slice_id, later_slice) = sliced_objects(&store);
        let first = request(Action::SlicePlateOpened {
            preview_id: local.preview.clone(),
            slice_id: slice_id.clone(),
            plate: 2,
        });
        let wire = serde_json::to_value(&first).unwrap();
        let (created, record) = append(&store, &local.sid, first).unwrap();
        assert!(created);
        assert_eq!(
            record["action"],
            json!({"kind":"slice_plate_opened","preview_id":local.preview,"slice_id":slice_id,"plate":2})
        );
        assert_eq!(
            list(&store, &local.sid).unwrap()["records"],
            json!([record])
        );
        let mut changed = wire.clone();
        changed["action"]["plate"] = json!(1);
        let error =
            append(&store, &local.sid, serde_json::from_value(changed).unwrap()).unwrap_err();
        assert_eq!(
            (error.status, error.code),
            (409, "action_submission_conflict")
        );
        assert_eq!(
            store
                .connection()
                .unwrap()
                .query_row(
                    "SELECT state FROM slice_jobs WHERE id=?1",
                    [&later_slice],
                    |row| row.get::<_, String>(0)
                )
                .unwrap(),
            "running"
        );
        drop(store);
        let reopened = Store::open(root.path().into()).unwrap();
        assert_eq!(
            append(&reopened, &local.sid, serde_json::from_value(wire).unwrap()).unwrap(),
            (false, record)
        );
    }

    #[test]
    fn slice_plate_opened_rejects_wrong_owner_plate_or_unready_archive() {
        let (_root, store) = setup();
        let (local, slice_id, later_slice) = sliced_objects(&store);
        let foreign = objects(&store);
        let before = list(&store, &local.sid).unwrap();
        for (sid, preview_id, requested_slice, plate, expected) in [
            (
                &foreign.sid,
                &local.preview,
                &slice_id,
                2,
                (422, "invalid_reference"),
            ),
            (
                &local.sid,
                &foreign.preview,
                &slice_id,
                2,
                (422, "invalid_reference"),
            ),
            (
                &local.sid,
                &local.other_preview,
                &slice_id,
                2,
                (422, "invalid_reference"),
            ),
            (
                &local.sid,
                &local.preview,
                &slice_id,
                0,
                (422, "invalid_reference"),
            ),
            (
                &local.sid,
                &local.preview,
                &slice_id,
                3,
                (422, "invalid_reference"),
            ),
            (
                &local.sid,
                &local.preview,
                &later_slice,
                2,
                (409, "slice_not_ready"),
            ),
            (
                &local.sid,
                &local.preview,
                &Uuid::new_v4().to_string(),
                2,
                (404, "not_found"),
            ),
            (
                &local.sid,
                &local.preview,
                &"../../archive".into(),
                2,
                (422, "invalid_reference"),
            ),
        ] {
            let error = append(
                &store,
                sid,
                request(Action::SlicePlateOpened {
                    preview_id: preview_id.clone(),
                    slice_id: requested_slice.clone(),
                    plate,
                }),
            )
            .unwrap_err();
            assert_eq!((error.status, error.code), expected);
        }
        assert_eq!(list(&store, &local.sid).unwrap(), before);
        assert_eq!(list(&store, &foreign.sid).unwrap()["retained_count"], 0);
        let wire = json!({"kind":"slice_plate_opened","preview_id":local.preview,"slice_id":slice_id,"plate":2});
        for (field, value) in [
            ("plate", json!(-1)),
            ("plate", json!(4_294_967_296_u64)),
            ("path", json!("/tmp/archive")),
        ] {
            let mut invalid = wire.clone();
            invalid[field] = value;
            assert!(serde_json::from_value::<Action>(invalid).is_err());
        }
    }

    #[test]
    fn actions_are_typed_and_require_every_object_in_the_selected_session() {
        let (_root, store) = setup();
        let local = objects(&store);
        let foreign = objects(&store);
        for action in [
            Action::PreviewOpened {
                preview_id: local.preview.clone(),
            },
            Action::Compared {
                before_preview_id: local.preview.clone(),
                after_preview_id: local.other_preview.clone(),
            },
            Action::AnnotationSelected {
                annotation_id: local.annotation.clone(),
            },
            Action::MessageSent {
                message_id: local.message,
            },
            Action::EventInspected {
                event_id: local.event,
            },
        ] {
            let (created, record) = append(&store, &local.sid, request(action)).unwrap();
            assert!(created);
            assert_eq!(record["session_id"], local.sid);
            assert_eq!(record["origin"], ORIGIN);
        }
        let before = list(&store, &local.sid).unwrap();
        for action in [
            Action::PreviewOpened {
                preview_id: foreign.preview.clone(),
            },
            Action::Compared {
                before_preview_id: local.preview.clone(),
                after_preview_id: foreign.preview.clone(),
            },
            Action::Compared {
                before_preview_id: foreign.preview,
                after_preview_id: local.preview,
            },
            Action::AnnotationSelected {
                annotation_id: foreign.annotation,
            },
            Action::MessageSent {
                message_id: foreign.message,
            },
            Action::EventInspected {
                event_id: foreign.event,
            },
            Action::PreviewOpened {
                preview_id: "../../missing".into(),
            },
            Action::PreviewOpened {
                preview_id: Uuid::new_v4().to_string(),
            },
            Action::AnnotationSelected {
                annotation_id: "/tmp/not-an-id".into(),
            },
            Action::MessageSent { message_id: -1 },
        ] {
            let error = append(&store, &local.sid, request(action)).unwrap_err();
            assert_eq!((error.status, error.code), (422, "invalid_reference"));
        }
        assert_eq!(list(&store, &local.sid).unwrap(), before);
        for value in [
            json!({"submission_id":Uuid::new_v4().to_string(),"action":{"kind":"message_sent","message_id":1},"url":"https://example.invalid"}),
            json!({"submission_id":Uuid::new_v4().to_string(),"action":{"kind":"preview_opened","preview_id":"id","path":"/tmp/file"}}),
            json!({"submission_id":Uuid::new_v4().to_string(),"action":{"kind":"fetch_url","url":"https://example.invalid"}}),
        ] {
            assert!(serde_json::from_value::<ActionInput>(value).is_err());
        }
    }

    #[test]
    fn retained_submission_replays_exact_record_and_rejects_different_action() {
        let (root, store) = setup();
        let local = objects(&store);
        let first = request(Action::PreviewOpened {
            preview_id: local.preview.clone(),
        });
        let wire = serde_json::to_value(&first).unwrap();
        let (created, record) = append(&store, &local.sid, first).unwrap();
        assert!(created);
        let before = list(&store, &local.sid).unwrap();
        assert_eq!(
            before["retained_bytes"].as_u64(),
            Some(record.to_string().len() as u64)
        );
        assert!(record["recorded_at"].as_str().unwrap().ends_with('Z'));
        assert_eq!(
            append(
                &store,
                &local.sid,
                serde_json::from_value(wire.clone()).unwrap()
            )
            .unwrap(),
            (false, record.clone())
        );
        let mut conflict = wire.clone();
        conflict["action"] = json!({"kind":"message_sent","message_id":local.message});
        let error = append(
            &store,
            &local.sid,
            serde_json::from_value(conflict).unwrap(),
        )
        .unwrap_err();
        assert_eq!(
            (error.status, error.code),
            (409, "action_submission_conflict")
        );
        assert_eq!(list(&store, &local.sid).unwrap(), before);
        drop(store);
        let reopened = Store::open(root.path().into()).unwrap();
        assert_eq!(
            append(&reopened, &local.sid, serde_json::from_value(wire).unwrap()).unwrap(),
            (false, record)
        );
        assert_eq!(list(&reopened, &local.sid).unwrap(), before);
    }

    #[test]
    fn count_limit_is_global_but_snapshots_and_eviction_stats_are_session_scoped() {
        let (_root, store) = setup();
        let a = objects(&store);
        let b = objects(&store);
        let mut first = Vec::new();
        for index in 0..202 {
            let target = if index % 2 == 0 { &a } else { &b };
            let (_, record) = append(
                &store,
                &target.sid,
                request(Action::MessageSent {
                    message_id: target.message,
                }),
            )
            .unwrap();
            if index < 2 {
                first.push(record);
            }
        }
        let count: i64 = store
            .connection()
            .unwrap()
            .query_row("SELECT COUNT(*) FROM feedback_actions", [], |row| {
                row.get(0)
            })
            .unwrap();
        assert_eq!(count, MAX_RECORDS);
        for (target, evicted) in [(&a, &first[0]), (&b, &first[1])] {
            let saved = list(&store, &target.sid).unwrap();
            assert_eq!(saved["retained_count"], 100);
            assert_eq!(saved["evicted_count"], 1);
            assert_eq!(
                saved["evicted_bytes"].as_u64(),
                Some(evicted.to_string().len() as u64)
            );
            assert_eq!(saved["limits"]["scope"], "api_data_store");
            assert!(
                saved["records"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .all(|row| row["session_id"] == target.sid)
            );
        }
        // Eviction deliberately ends the bounded idempotency window.
        let replay: ActionInput = serde_json::from_value(
            json!({"submission_id":first[0]["submission_id"],"action":first[0]["action"]}),
        )
        .unwrap();
        let (created, newer) = append(&store, &a.sid, replay).unwrap();
        assert!(created);
        assert!(newer["sequence"].as_i64().unwrap() > first[0]["sequence"].as_i64().unwrap());
    }

    #[test]
    fn compared_uuid_records_exhaust_byte_budget_before_count_limit() {
        let (_root, store) = setup();
        let local = objects(&store);
        let mut originals = Vec::new();
        for _ in 0..200 {
            originals.push(
                append(
                    &store,
                    &local.sid,
                    request(Action::Compared {
                        before_preview_id: local.preview.clone(),
                        after_preview_id: local.other_preview.clone(),
                    }),
                )
                .unwrap()
                .1,
            );
        }
        assert!(originals[0].to_string().len() > (MAX_BYTES / MAX_RECORDS) as usize);
        let saved = list(&store, &local.sid).unwrap();
        let retained = saved["retained_count"].as_u64().unwrap() as usize;
        let evicted = saved["evicted_count"].as_u64().unwrap() as usize;
        assert!(retained < MAX_RECORDS as usize && evicted > 0);
        assert_eq!(retained + evicted, originals.len());
        assert!(saved["retained_bytes"].as_i64().unwrap() <= MAX_BYTES);
        assert_eq!(
            saved["evicted_bytes"].as_u64().unwrap(),
            originals[..evicted]
                .iter()
                .map(|row| row.to_string().len() as u64)
                .sum::<u64>()
        );
        assert_eq!(saved["records"], json!(originals[evicted..]));
        let inconsistent: i64 = store.connection().unwrap().query_row(
            "SELECT COUNT(*) FROM feedback_actions WHERE byte_length<>length(CAST(record AS BLOB))",[],|row|row.get(0),
        ).unwrap();
        assert_eq!(inconsistent, 0);
    }
}
