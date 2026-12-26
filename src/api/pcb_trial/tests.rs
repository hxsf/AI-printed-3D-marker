//! Synthetic host replies exercise the transaction boundary only. Real saved
//! picks and the production single-worker HTTP ingress are covered separately.
use super::*;
use crate::store::source_parameter_tests::declared_archive;
use std::thread;

const PROJECT: &str = "private-project";
const FULL: &str =
    "把选中的控制板沿装配 X 负方向移动 1 毫米，线束插拔包络沿 +X 方向 18×6×6 mm，最小间隙1毫米";

#[test]
fn ask_only_for_unspecified_values_and_keep_the_original_frame() {
    let (first, _) = Intent::parse(None, "把选中的控制板沿装配 X 负方向移动 4 毫米").unwrap();
    assert_eq!(
        first.missing(),
        ["harness_insertion_envelope_mm", "minimum_gap_mm"]
    );
    assert!(Intent::parse(Some(first), "1").is_err());
    let (second, _) = Intent::parse(Some(first), "最小间隙1 mm").unwrap();
    assert_eq!(second.missing(), ["harness_insertion_envelope_mm"]);
    let (third, _) = Intent::parse(Some(second), "18×6×6").unwrap();
    assert!(third.missing().is_empty());
    let (changed, correction) = Intent::parse(Some(third), "总位移改为 5 毫米。").unwrap();
    assert!(correction);
    let job = changed
        .job("example", &json!({"driver":{"value_mm":20}}))
        .unwrap();
    assert_eq!(job["delta_x_mm"], -5.0);
    assert_eq!(job["expected_old_mm"], 20);
    assert_eq!(job.as_object().unwrap().len(), 6);
    assert!(Intent::parse(Some(changed), "5").is_err());
    assert!(Intent::parse(None, "改成5毫米").is_err());
}

#[test]
fn unsafe_or_ambiguous_words_cannot_complete_a_job() {
    let (first, _) =
        Intent::parse(None, "沿装配 X 轴移动 4 mm，包络18×6×6毫米，最小间隙1毫米").unwrap();
    assert_eq!(first.missing(), ["direction"]);
    assert!(Intent::parse(Some(first), "4").is_err());
    assert!(
        Intent::parse(Some(first), "X轴负方向")
            .unwrap()
            .0
            .missing()
            .is_empty()
    );
    let (missing, _) =
        Intent::parse(None, "沿装配X轴负方向移动，包络18×6×6mm，最小间隙1mm").unwrap();
    assert_eq!(missing.missing(), ["magnitude_mm"]);
    assert!(
        Intent::parse(Some(missing), "4.25")
            .unwrap()
            .0
            .missing()
            .is_empty()
    );
    for bad in [
        "沿装配X正方向移动4mm",
        "沿装配Y负方向移动4mm",
        "不要沿装配X负方向移动4毫米",
        "沿装配X负方向移动4mm或5mm",
        "沿装配X负方向移动8.01mm",
        "沿装配X负方向移动-4mm",
        "沿装配X负方向移动4.000毫米",
        "沿装配X负方向移动4mm，最小间隙1mm，最小间隙1mm",
        "沿装配X负方向移动4mm，包络沿-X方向18×6×6mm",
        "沿装配X负方向移动4mm，包络1 8×6×6mm",
        "沿装配X负方向移动4mm，最小间隙1cm",
        "沿装配X负方向移动4mm，包络18×6×7mm",
        "沿装配X负方向移动4mm，最小间隙-1mm",
        "沿装配X负方向移动4mm，使用脚本a.py",
    ] {
        assert!(Intent::parse(None, bad).is_err(), "{bad}");
    }
}

struct Fixture {
    data: tempfile::TempDir,
    store: Store,
    sid: String,
    inspection: Value,
}

impl Fixture {
    fn new() -> Self {
        // Reuse a local storage fixture, never pass these synthetic rows to CAD.
        let (data, store, sid, pid) = declared_archive(false);
        let inspection = {
            let mut conn = store.connection().unwrap();
            let tx = conn.transaction().unwrap();
            tx.execute(
                "INSERT INTO projects(project_id,name,default_session_id,start)
                VALUES (?1,'fixture',?2,'{}')",
                params![PROJECT, sid],
            )
            .unwrap();
            tx.execute(
                "INSERT INTO project_sessions(project_id,session_id,submission_id)
                VALUES (?1,?2,'fixture')",
                params![PROJECT, sid],
            )
            .unwrap();
            tx.execute("CREATE TABLE registered(id TEXT PRIMARY KEY)", [])
                .unwrap();
            let manifest: String = tx
                .query_row(
                    "SELECT manifest_sha256 FROM preview_snapshots WHERE preview_id=?1",
                    [&pid],
                    |r| r.get(0),
                )
                .unwrap();
            let commit = crate::source_git::source_commit(&tx, &pid)
                .unwrap()
                .unwrap();
            tx.commit().unwrap();
            json!({"message_id":0,"session_id":sid,"attachment_id":"board",
                "reference":{"preview_id":pid,"entity_id":"Board/face-0001","kind":"face"},
                "manifest_sha256":manifest,"driver":{"value_mm":20},
                "cad_identity":{"preview_id":"synthetic-v1"},
                "source_context":{"base_preview_id":pid,"source_commit_id":commit,"expected_input_revision":1}})
        };
        Self {
            data,
            store,
            sid,
            inspection,
        }
    }

    fn submit(&mut self, text: &str, reply: Option<&str>) -> String {
        let mut conn = self.store.connection().unwrap();
        let tx = conn
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        let attachments = if reply.is_none() {
            json!([{"id":"board","preview_id":self.inspection["reference"]["preview_id"],
                "source":{"kind":"annotation","annotation":{"reference":self.inspection["reference"]}}}])
        } else {
            json!([])
        };
        tx.execute("INSERT INTO conversation_messages(session_id,submission_id,request_sha256,text,attachments)
            VALUES (?1,?2,'fixture',?3,?4)",params![self.sid,Uuid::new_v4().to_string(),text,attachments.to_string()]).unwrap();
        let id = tx.last_insert_rowid();
        if reply.is_none() {
            self.inspection["message_id"] = json!(id);
        }
        let record = json!({"id":id,"text":text});
        Prepared {
            inspection: self.inspection.clone(),
            online: Arc::new(AtomicBool::new(true)),
            request: Uuid::new_v4().to_string(),
            proposal: None,
        }
        .accept(
            &self.store,
            &tx,
            &self.sid,
            &record,
            &Target {
                project_id: PROJECT.into(),
                manifest_sha256: self.inspection["manifest_sha256"]
                    .as_str()
                    .unwrap()
                    .to_owned(),
                reply_to: reply.map(str::to_owned),
            },
        )
        .unwrap();
        let request: String = tx
            .query_row(
                "SELECT request_id FROM pcb_trials WHERE message_id=?1",
                [id],
                |r| r.get(0),
            )
            .unwrap();
        tx.commit().unwrap();
        request
    }

    fn trial(&self, id: &str) -> Trial {
        load(&self.store.connection().unwrap(), PROJECT, id).unwrap()
    }

    fn registered(&self) -> i64 {
        self.store
            .connection()
            .unwrap()
            .query_row("SELECT count(*) FROM registered", [], |r| r.get(0))
            .unwrap()
    }
}

fn success(job: &Value) -> Value {
    json!({"status":"preview_only","request_id":job["request_id"],"write_supported":false,
        "confirmation_required":true,"parent":{"identity":job["inspection"]["cad_identity"],
        "manifest_sha256":job["inspection"]["manifest_sha256"]},
        "before_mm":20,"after_mm":20.+job["delta_x_mm"].as_f64().unwrap()})
}

fn register(conn: &Connection, id: &str) -> Result<Value> {
    conn.execute("INSERT INTO registered(id) VALUES (?1)", [id])?;
    Ok(json!({"candidate_id":id}))
}

#[test]
fn one_claim_across_connections_no_takeover_on_restart_and_atomic_registration() {
    let mut f = Fixture::new();
    let id = f.submit(FULL, None);
    let mut jobs = thread::scope(|scope| {
        let handles: Vec<_> = (0..6)
            .map(|_| {
                scope.spawn(|| {
                    let store = Store::open(f.data.path().into()).unwrap();
                    claim(&store, PROJECT, &id).unwrap()
                })
            })
            .collect();
        handles
            .into_iter()
            .filter_map(|h| h.join().unwrap())
            .collect::<Vec<_>>()
    });
    assert_eq!(jobs.len(), 1);
    let job = jobs.remove(0);
    assert_eq!(job["inspection"], f.inspection);
    assert_eq!(job["delta_x_mm"], -1.);
    let reopened = Store::open(f.data.path().into()).unwrap();
    assert!(claim(&reopened, PROJECT, &id).unwrap().is_none());
    let answer = success(&job);
    for (field, value) in [
        ("request_id", json!("other")),
        ("before_mm", json!(19)),
        ("after_mm", json!(16)),
        ("write_supported", json!(true)),
        ("confirmation_required", json!(false)),
        ("parent", json!({})),
    ] {
        let mut bad = answer.clone();
        bad[field] = value;
        assert!(
            finish(&reopened, PROJECT, &job, &bad, |_| panic!(
                "untrusted reply"
            ))
            .is_err()
        );
    }
    let mut wrong = job.clone();
    wrong["delta_x_mm"] = json!(-4.);
    assert!(
        finish(&reopened, PROJECT, &wrong, &success(&wrong), |_| panic!(
            "wrong job"
        ))
        .is_err()
    );
    assert!(
        finish(&reopened, PROJECT, &job, &answer, |tx| {
            register(tx, &id)?;
            Err(Error::invalid("synthetic registration failure"))
        })
        .is_err()
    );
    assert_eq!(f.registered(), 0);
    assert_eq!(f.trial(&id).status, "running");
    let ok = thread::scope(|scope| {
        let handles: Vec<_> = (0..4)
            .map(|_| {
                scope.spawn(|| {
                    let store = Store::open(f.data.path().into()).unwrap();
                    finish(&store, PROJECT, &job, &answer, |tx| register(tx, &id)).is_ok()
                })
            })
            .collect();
        handles
            .into_iter()
            .map(|h| h.join().unwrap())
            .filter(|ok| *ok)
            .count()
    });
    assert_eq!(ok, 1);
    assert_eq!(f.registered(), 1);
    assert_eq!(f.trial(&id).status, "preview_only");
}

#[test]
fn corrections_from_the_same_root_keep_completed_results_and_fence_late_ones() {
    let mut f = Fixture::new();
    let one = f.submit(FULL, None);
    let job = claim(&f.store, PROJECT, &one).unwrap().unwrap();
    finish(
        &f.store,
        PROJECT,
        &job,
        &json!({"status":"rejected","request_id":one,
        "reason":"insufficient_clearance"}),
        |_| panic!("rejected result"),
    )
    .unwrap();
    let four = f.submit("改成 4 毫米", Some(&one));
    let job = claim(&f.store, PROJECT, &four).unwrap().unwrap();
    assert_eq!(job["delta_x_mm"], -4.);
    finish(&f.store, PROJECT, &job, &success(&job), |tx| {
        register(tx, &four)
    })
    .unwrap();
    let preserved = f.trial(&four).result;
    let five = f.submit("改成 5 毫米", Some(&four));
    let late = claim(&f.store, PROJECT, &five).unwrap().unwrap();
    assert_eq!(late["inspection"], job["inspection"]);
    assert_eq!(late["expected_old_mm"], 20);
    assert_eq!(late["delta_x_mm"], -5.);
    let six = f.submit("改为 6 mm", Some(&five));
    assert_eq!(
        finish(&f.store, PROJECT, &late, &success(&late), |_| panic!(
            "obsolete"
        ))
        .unwrap_err()
        .code,
        "stale_selection"
    );
    assert_eq!(f.trial(&five).status, "rejected");
    let current = claim(&f.store, PROJECT, &six).unwrap().unwrap();
    finish(&f.store, PROJECT, &current, &success(&current), |tx| {
        register(tx, &six)
    })
    .unwrap();
    assert_eq!(f.trial(&four).result, preserved);
    for request in [&four, &six] {
        let view = status(&f.store, PROJECT, &f.sid, request).unwrap();
        assert_eq!(view["status"], "preview_only");
        assert_eq!(view["candidate"]["candidate_id"], *request);
        assert_eq!(view["write_supported"], false);
        assert_eq!(view["confirmation_required"], true);
    }
    assert_eq!(f.registered(), 2);
    assert_eq!(f.store.session(&f.sid).unwrap()["input_revision"], 1);
}

#[test]
fn original_point_and_receipt_are_immutable_even_when_a_job_goes_stale_before_claim() {
    let mut f = Fixture::new();
    let id = f.submit(FULL, None);
    {
        let conn = f.store.connection().unwrap();
        for sql in [
            "UPDATE conversation_messages SET attachments='[]'",
            "UPDATE conversation_messages SET text='改成5毫米'",
            "UPDATE pcb_trials SET inspection='{}'",
            "UPDATE pcb_trials SET request_id='changed'",
            "DELETE FROM pcb_trials",
        ] {
            assert!(conn.execute(sql, []).is_err(), "{sql}");
        }
        conn.execute("UPDATE sessions SET input_revision=2 WHERE id=?1", [&f.sid])
            .unwrap();
    }
    assert_eq!(
        claim(&f.store, PROJECT, &id).unwrap_err().code,
        "stale_selection"
    );
    assert!(claim(&f.store, PROJECT, &id).unwrap().is_none());
    assert_eq!(f.trial(&id).status, "rejected");
    assert_eq!(f.registered(), 0);
}

#[test]
fn change_of_version_revision_or_project_occupancy_blocks_completion() {
    for change in ["version", "revision", "busy"] {
        let mut f = Fixture::new();
        let id = f.submit(FULL, None);
        let job = claim(&f.store, PROJECT, &id).unwrap().unwrap();
        {
            let conn = f.store.connection().unwrap();
            match change {
                "version" => {
                    // Same session, revision, source, CAD identity and manifest.
                    // Only the selected archive ID differs.
                    conn.execute_batch(
                        "INSERT INTO previews SELECT 'other',session_id,attempt_id,input_revision,
                            base_preview_id,source_python,parameters,geometry_refs,stl,sha256 FROM previews;
                         INSERT INTO preview_snapshots SELECT 'other',cad_identity,manifest_sha256
                            FROM preview_snapshots;
                         INSERT INTO preview_source_commits SELECT 'other',commit_id FROM preview_source_commits;
                         UPDATE sessions SET current_preview_id='other';"
                    ).unwrap();
                }
                "revision" => {
                    conn.execute("UPDATE sessions SET input_revision=2 WHERE id=?1", [&f.sid])
                        .unwrap();
                }
                _ => {
                    let sid = crate::store::insert_session(&conn).unwrap();
                    conn.execute(
                        "INSERT INTO project_sessions(project_id,session_id,submission_id)
                         VALUES (?1,?2,'sibling')",
                        params![PROJECT, sid],
                    )
                    .unwrap();
                    conn.execute("UPDATE sessions SET state='running' WHERE id=?1", [&sid])
                        .unwrap();
                }
            }
        }
        let err = finish(&f.store, PROJECT, &job, &success(&job), |_| {
            panic!("wrong binding")
        })
        .unwrap_err();
        assert_eq!(
            err.code,
            if change == "busy" {
                "project_busy"
            } else {
                "stale_selection"
            }
        );
        assert_eq!(f.registered(), 0);
        assert_eq!(f.trial(&id).status, "rejected");
    }
}
