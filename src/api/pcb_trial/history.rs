//! Read-only review and a private selection receipt. Never call CAD, reopen a
//! host file or move a session pointer from these paths.
use super::{Edge, Host, Trial, current, load, native, rect, stale};
use crate::{
    api::{Body, run},
    provider::Provider,
    snapshot::hash,
    store::{Error, Result, Store, parse},
};
use axum::{
    Extension, Json,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::Deserialize;
use serde_json::{Value, json};
use std::sync::Arc;
use uuid::Uuid;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Confirmation {
    submission_id: String,
    project_id: String,
    candidate_id: String,
    manifest_sha256: String,
}

fn conflict() -> Error {
    Error::new(409, "submission_conflict", "确认回执已绑定其他内容。")
}

pub(super) fn is_digest(v: &str) -> bool {
    v.len() == 64
        && v.bytes()
            .all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f'))
}

/// Only an immutable successful registration can be selected. Both historical
/// and new requests carry the candidate identity, its manifest and four hashes.
pub(super) fn candidate<'a>(trial: &'a Trial, request: &str) -> Result<&'a Value> {
    let result = trial.result.as_ref().ok_or_else(stale)?;
    let item = &result["candidate"];
    if trial.status != "preview_only" {
        return Err(stale());
    }
    validate_item(trial, request, item)?;
    Ok(item)
}

// Also called before the registration transaction commits. Never trust a
// plausible endpoint if the callback names another fixture or child version.
fn validate_item(trial: &Trial, request: &str, item: &Value) -> Result<()> {
    let identity = &item["identity"];
    if item["request_id"] != request
        || item["candidate_id"] != identity["preview_id"]
        || !item["candidate_id"]
            .as_str()
            .and_then(|s| s.strip_prefix("preview-"))
            .is_some_and(is_digest)
        || !item["manifest_sha256"].as_str().is_some_and(is_digest)
        || if rect::dynamic(&trial.inspection) {
            let binding = rect::Binding::read(&trial.inspection["binding"])?;
            let after = item["after_mm"].as_f64().ok_or_else(stale)?;
            let before = trial
                .continuation
                .as_ref()
                .map_or(binding.depth(), |p| p.depth());
            let root = &trial.inspection["cad_identity"];
            let uid = root["model_uid"]
                .as_str()
                .and_then(|s| s.strip_prefix("local-pocket-"))
                .ok_or_else(stale)?;
            !rect::identity(identity, uid, rect::CHILD)
                || identity["preview_id"] == root["preview_id"]
                || identity["geometry_sha256"] == root["geometry_sha256"]
                || trial.continuation.as_ref().is_some_and(|parent| {
                    let p = parent.version();
                    item["candidate_id"] == p["identity"]["preview_id"]
                        || identity["geometry_sha256"] == p["identity"]["geometry_sha256"]
                        || item["manifest_sha256"] == p["manifest_sha256"]
                        || item.get("native_file").is_none()
                        || item["native_file"]["sha256"] == p["fcstd_sha256"]
                })
                || after <= before
                || after > binding.maximum()
                || rect::units(after).is_err()
                || item["before_mm"].as_f64() != Some(before)
                || item["pocket_depth_mm"].as_f64() != Some(after)
                || !item["floor_z_mm"]
                    .as_f64()
                    .is_some_and(|z| (z + after).abs() <= 1e-5)
                || !item["removed_mm3"]
                    .as_f64()
                    .is_some_and(|v| (v - binding.area() * (after - before)).abs() <= 1e-4)
        } else if super::pocket(&trial.inspection) {
            identity["model_uid"] != "public-freecad-partdesign"
                || identity["part_id"] != "Body"
                || identity["version"] != "partdesign-v2"
                || !item["after_mm"]
                    .as_f64()
                    .is_some_and(|x| x > 15. && x <= 17.)
        } else if super::r1(&trial.inspection) {
            identity["model_uid"] != "public-review-fixture-r1"
                || identity["part_id"] != "fixture-assembly"
                || identity["version"] != "r1-native-v2"
                || !item["after_mm"]
                    .as_f64()
                    .is_some_and(|x| x > 10. && x <= 11.)
        } else {
            identity["model_uid"] != "public-freecad-pcb"
                || identity["part_id"] != "pcb-assembly"
                || !item["after_mm"]
                    .as_f64()
                    .is_some_and(|x| (12.0..20.0).contains(&x))
        }
    {
        return Err(stale());
    }
    Ok(())
}

pub(super) fn verify_registered(
    conn: &Connection,
    project: &str,
    trial: &Trial,
    request: &str,
    item: &Value,
) -> Result<()> {
    validate_item(trial, request, item)?;
    Edge::verify_registration(conn, project, request, trial, item)?;
    let sid = &trial.sid;
    let list = item["artifacts"]
        .as_array()
        .filter(|a| a.len() == 4)
        .ok_or_else(stale)?;
    for name in [
        "model.glb",
        "model.stl",
        "model.brep",
        "geometry-index.json",
    ] {
        let descriptor = list.iter().find(|d| d["name"] == name).ok_or_else(stale)?;
        let (sha, content): (String, Vec<u8>) = conn
            .query_row(
                "SELECT sha256,content FROM pcb_trial_artifacts
             WHERE request_id=?1 AND candidate_id=?2 AND name=?3
             AND typeof(content)='blob' AND length(content) BETWEEN 1 AND 4194304",
                params![request, item["candidate_id"].as_str(), name],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?
            .ok_or_else(stale)?;
        if descriptor["download_url"]
            != format!("/v1/sessions/{sid}/pcb-trials/{request}/artifacts/{name}")
            || descriptor["sha256"] != sha
            || descriptor["byte_length"] != content.len()
            || hash(&content) != sha
            || (name == "model.brep" && item["identity"]["geometry_sha256"] != sha)
        {
            return Err(stale());
        }
    }
    Ok(())
}

pub(super) fn receipt(conn: &Connection, sid: &str, request: &str) -> Result<Option<Value>> {
    Ok(conn
        .query_row(
            "SELECT receipt FROM pcb_trial_confirmations WHERE session_id=?1 AND request_id=?2",
            params![sid, request],
            |row| parse(row.get(0)?),
        )
        .optional()?)
}

pub(super) async fn confirm(
    State(store): State<Arc<Store>>,
    Extension(host): Extension<Arc<Host>>,
    Extension(provider): Extension<Provider>,
    Path((sid, request)): Path<(String, String)>,
    headers: HeaderMap,
    Body(input): Body<Confirmation>,
) -> Result<(StatusCode, Json<Value>)> {
    if !Uuid::parse_str(&input.submission_id).is_ok_and(|u| u.to_string() == input.submission_id) {
        return Err(Error::invalid("Expected a canonical submission UUID"));
    }
    run(store, move |s| {
        select(s, &host.project_id, &sid, &request, input, || {
            native::authorize(&host, &provider, &sid, &headers)
        })
    })
    .await
}

fn select(
    store: &Store,
    project: &str,
    sid: &str,
    request: &str,
    input: Confirmation,
    authorize: impl FnOnce() -> Result<()>,
) -> Result<(StatusCode, Json<Value>)> {
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let trial = load(&tx, project, request)?;
    if trial.sid != sid {
        return Err(Error::missing());
    }
    let dynamic = rect::dynamic(&trial.inspection);
    if dynamic {
        let item = candidate(&trial, request)?;
        if item.get("native_file").is_none() {
            // Old dynamic receipts never carried an independently archived file.
            return Err(stale());
        }
        authorize()?;
        // Replays, too, require the current root and all five files.
        native::review(&tx, project, &trial, request, item)?;
    }
    let saved = tx
        .query_row(
            "SELECT receipt FROM pcb_trial_confirmations WHERE session_id=?1 AND submission_id=?2",
            params![sid, input.submission_id],
            |r| parse(r.get(0)?),
        )
        .optional()?;
    if let Some(saved) = saved {
        if saved["request_id"] != request
            || saved["project_id"] != input.project_id
            || saved["manifest_sha256"] != input.manifest_sha256
            || saved["candidate_id"] != input.candidate_id
        {
            return Err(conflict());
        }
        if dynamic {
            native::check_receipt(&saved, project, sid, candidate(&trial, request)?)?;
        }
        return Ok((StatusCode::OK, Json(saved)));
    }
    if project != input.project_id {
        return Err(stale());
    }
    if !dynamic {
        current(
            store,
            &tx,
            project,
            sid,
            &trial.inspection["source_context"],
            trial.inspection["manifest_sha256"]
                .as_str()
                .ok_or_else(stale)?,
        )?;
    }
    let item = candidate(&trial, request)?;
    if item["candidate_id"] != input.candidate_id
        || item["manifest_sha256"] != input.manifest_sha256
    {
        return Err(stale());
    }
    if receipt(&tx, sid, request)?.is_some() {
        return Err(conflict());
    }
    if !dynamic {
        verify_registered(&tx, project, &trial, request, item)?;
    }
    let saved = json!({
        "status":"confirmed", "confirmation_id":Uuid::new_v4().to_string(),
        "submission_id":input.submission_id,"project_id":project,"session_id":sid,
        "request_id":request,"candidate_id":input.candidate_id,"manifest_sha256":input.manifest_sha256,
        "write_supported":false
    });
    tx.execute("INSERT INTO pcb_trial_confirmations(request_id,project_id,session_id,submission_id,receipt)
        VALUES (?1,?2,?3,?4,?5)",params![request,project,sid,input.submission_id,saved.to_string()])?;
    tx.commit()?;
    Ok((StatusCode::CREATED, Json(saved)))
}

// Controlled registrations exercise the real transaction boundary only. The
// native source builds and the candidate channel are separate HTTP checks.
#[cfg(test)]
mod tests {
    use super::super::{Prepared, Submission, claim, finish};
    use super::*;
    use crate::store::source_parameter_tests::declared_archive;
    use std::sync::atomic::AtomicBool;

    fn reply(job: &Value, parent: &Value, after: f64) -> Value {
        let manifest = hash(job["request_id"].as_str().unwrap().as_bytes());
        let candidate = format!("preview-{manifest}");
        json!({"status":"preview_only","request_id":job["request_id"],"candidate_id":candidate,
            "write_supported":false,"confirmation_required":true,"parent":parent,
            "before_mm":job["expected_old_mm"],"after_mm":after,
            "version":{"manifest_sha256":manifest,"identity":{"preview_id":candidate,
                "model_uid":"public-freecad-pcb","part_id":"pcb-assembly",
                "geometry_sha256":hash(b"model.brep")}}})
    }

    fn register(tx: &Connection, sid: &str, answer: &Value) -> Result<Value> {
        let request = answer["request_id"].as_str().unwrap();
        let id = answer["candidate_id"].as_str().unwrap();
        let mut artifacts = Vec::new();
        for name in [
            "model.glb",
            "model.stl",
            "model.brep",
            "geometry-index.json",
        ] {
            let bytes = name.as_bytes();
            let sha = hash(bytes);
            tx.execute(
                "INSERT INTO pcb_trial_artifacts(request_id,candidate_id,name,sha256,content)
                VALUES (?1,?2,?3,?4,?5)",
                params![request, id, name, sha, bytes],
            )?;
            artifacts.push(json!({"name":name,"byte_length":bytes.len(),"sha256":sha,
                "download_url":format!("/v1/sessions/{sid}/pcb-trials/{request}/artifacts/{name}")}));
        }
        Ok(
            json!({"request_id":request,"candidate_id":id,"parent":answer["parent"],
            "before_mm":answer["before_mm"],"after_mm":answer["after_mm"],"artifacts":artifacts,
            "identity":answer["version"]["identity"],"manifest_sha256":answer["version"]["manifest_sha256"]}),
        )
    }

    fn root(project: &str) -> Result<(tempfile::TempDir, Store, String, Value)> {
        let (data, store, sid, pid) = declared_archive(false);
        let mut conn = store.connection()?;
        let tx = conn.transaction()?;
        tx.execute(
            "INSERT INTO projects(project_id,name,default_session_id,start)
            VALUES (?1,'fixture',?2,'{}')",
            params![project, sid],
        )?;
        tx.execute(
            "INSERT INTO project_sessions(project_id,session_id,submission_id)
            VALUES (?1,?2,'fixture')",
            params![project, sid],
        )?;
        tx.commit()?;
        let manifest: String = conn.query_row(
            "SELECT manifest_sha256 FROM preview_snapshots WHERE preview_id=?1",
            [&pid],
            |r| r.get(0),
        )?;
        let commit = crate::source_git::source_commit(&conn, &pid)?.unwrap();
        drop(conn);
        let binding = json!({"manifest_sha256":manifest,
            "source_context":{"base_preview_id":pid,"source_commit_id":commit,"expected_input_revision":1}});
        Ok((data, store, sid, binding))
    }

    #[test]
    fn pocket_claim_requires_the_pending_root_and_an_exact_registration() -> Result<()> {
        use super::super::{agent, intent::Intent};
        let project = Uuid::new_v4().to_string();
        let (data, store, sid, binding) = root(&project)?;
        let (_, mut pick) = agent::tests::fixture(true);
        pick["session_id"] = json!(sid);
        pick["source_context"] = binding["source_context"].clone();
        pick["manifest_sha256"] = binding["manifest_sha256"].clone();
        let pid = &binding["source_context"]["base_preview_id"];
        pick["reference"]["preview_id"] = pid.clone();
        let original = Uuid::new_v4().to_string();
        let scope = agent::Scope::new(&project, &original)?;
        let question = Uuid::new_v4().to_string();
        let answer = Uuid::new_v4().to_string();
        let messages = Store::open(data.path().into())?;
        let mut conn = messages.connection()?;
        for (request, submission, text, amount) in [
            (&question, original, "这个槽再深一点", None),
            (&answer, Uuid::new_v4().to_string(), "2 毫米", Some(2.)),
        ] {
            let tx = conn.transaction()?;
            let mut target =
                json!({"project_id":project,"manifest_sha256":pick["manifest_sha256"]});
            let attachments = if amount.is_none() {
                json!([{"id":pick["attachment_id"],"preview_id":pid,
                    "source":{"kind":"annotation","annotation":{"reference":pick["reference"]}}}])
            } else {
                target["reply_to"] = json!(question);
                json!([])
            };
            tx.execute("INSERT INTO conversation_messages(session_id,submission_id,request_sha256,text,attachments)
                VALUES (?1,?2,'fixture',?3,?4)",params![sid,submission,text,attachments.to_string()])?;
            let id = tx.last_insert_rowid();
            let intent = Intent::increment(scope, amount);
            let proposal = agent::Proposal {
                intent,
                decision: agent::expected(&pick, intent)?,
            };
            Prepared {
                inspection: pick.clone(),
                online: Arc::new(AtomicBool::new(true)),
                request: request.to_owned(),
                proposal: Some(proposal),
            }
            .accept(
                &store,
                &tx,
                &sid,
                &json!({"id":id,"submission_id":submission,"text":text}),
                serde_json::from_value::<Submission>(target)?,
            )?;
            tx.commit()?;
            if amount.is_none() {
                pick["message_id"] = json!(id);
                assert!(claim(&store, &project, request)?.is_none());
            }
        }
        let job = claim(&store, &project, &answer)?.unwrap();
        assert_eq!(job["inspection"], pick);
        let parent =
            json!({"identity":pick["cad_identity"],"manifest_sha256":pick["manifest_sha256"]});
        let mut response = reply(&job, &parent, 17.);
        let identity = &mut response["version"]["identity"];
        identity["model_uid"] = json!("public-freecad-partdesign");
        identity["part_id"] = json!("Body");
        identity["version"] = json!("partdesign-v2");
        let mut wrong = response.clone();
        wrong["parent"]["manifest_sha256"] = json!("0".repeat(64));
        assert!(finish(&store, &project, &job, &wrong, |_| panic!("wrong parent")).is_err());
        for field in ["request_id", "parent", "artifact", "identity"] {
            let mut sent = response.clone();
            if field == "identity" {
                sent["version"]["identity"]["version"] = json!("partdesign-v1");
            }
            let mismatch = finish(&store, &project, &job, &sent, |tx| {
                let mut row = register(tx, &sid, &sent)?;
                match field {
                    "request_id" => row["request_id"] = json!(question),
                    "parent" => row["parent"] = wrong["parent"].clone(),
                    "artifact" => row["artifacts"][0]["sha256"] = json!("0".repeat(64)),
                    _ => (),
                }
                Ok(row)
            });
            assert_eq!(mismatch.unwrap_err().code, "stale_selection");
            let count: i64 = conn.query_row(
                "SELECT count(*) FROM pcb_trial_artifacts WHERE request_id=?1",
                [&answer],
                |r| r.get(0),
            )?;
            assert_eq!(count, 0);
            assert_eq!(load(&conn, &project, &answer)?.status, "running");
        }
        finish(&store, &project, &job, &response, |tx| {
            register(tx, &sid, &response)
        })?;
        let trial = load(&conn, &project, &answer)?;
        assert_eq!(candidate(&trial, &answer)?["parent"], parent);
        assert!(candidate(&trial, &question).is_err());
        assert!(claim(&store, &project, &answer)?.is_none());
        Ok(())
    }

    #[test]
    fn direct_parent_and_all_four_blobs_must_match_before_registration() -> Result<()> {
        let project = "synthetic";
        let (data, store, sid, binding) = root(project)?;
        let manifest = &binding["manifest_sha256"];
        let pid = &binding["source_context"]["base_preview_id"];
        // The incoming message and the producer use independent connections.
        let messages = Store::open(data.path().into())?;
        let mut conn = messages.connection()?;
        let mut inspection = json!({"message_id":0,"session_id":sid,"attachment_id":"board",
            "reference":{"preview_id":pid,"entity_id":"Board/face-0001","kind":"face"},
            "manifest_sha256":manifest,"driver":{"value_mm":20},"cad_identity":{"preview_id":"root"},
            "source_context":binding["source_context"]});
        let mut submit = |text: &str, origin: Option<Value>| -> Result<Value> {
            let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
            let mut target = json!({"project_id":project,"manifest_sha256":manifest});
            let attachments = if let Some(source) = origin {
                target["origin"] = source;
                json!([])
            } else {
                json!([{"id":"board","preview_id":pid,
                     "source":{"kind":"annotation","annotation":{"reference":inspection["reference"]}}}])
            };
            tx.execute("INSERT INTO conversation_messages(session_id,submission_id,request_sha256,text,attachments)
                VALUES (?1,?2,'fixture',?3,?4)",params![sid,Uuid::new_v4().to_string(),text,attachments.to_string()])?;
            let id = tx.last_insert_rowid();
            if inspection["message_id"] == 0 {
                inspection["message_id"] = json!(id);
            }
            Prepared {
                inspection: inspection.clone(),
                online: Arc::new(AtomicBool::new(true)),
                request: Uuid::new_v4().to_string(),
                proposal: None,
            }
            .accept(
                &store,
                &tx,
                &sid,
                &json!({"id":id,"text":text}),
                serde_json::from_value::<Submission>(target)?,
            )?;
            let request: String = tx.query_row(
                "SELECT request_id FROM pcb_trials WHERE message_id=?1",
                [id],
                |r| r.get(0),
            )?;
            tx.commit()?;
            Ok(claim(&store, project, &request)?.unwrap())
        };
        let root = submit("沿装配X负方向移动4毫米，包络18×6×6mm，最小间隙1毫米", None)?;
        let original =
            json!({"identity":root["inspection"]["cad_identity"],"manifest_sha256":manifest});
        let first = reply(&root, &original, 16.);
        finish(&store, project, &root, &first, |tx| {
            register(tx, &sid, &first)
        })?;
        let origin = json!({"kind":"candidate","request_id":first["request_id"],
            "candidate_id":first["candidate_id"],"manifest_sha256":first["version"]["manifest_sha256"]});
        let child = submit("再沿装配X负方向移1毫米", Some(origin))?;
        let second = reply(&child, &first["version"], 15.);
        let request = child["request_id"].as_str().unwrap();
        let mut wrong = second.clone();
        wrong["parent"] = original;
        assert!(finish(&store, project, &child, &wrong, |_| panic!("wrong parent")).is_err());
        for field in ["parent", "sha256"] {
            let result = finish(&store, project, &child, &second, |tx| {
                let mut row = register(tx, &sid, &second)?;
                if field == "parent" {
                    row["parent"] = wrong["parent"].clone();
                } else {
                    row["artifacts"][2]["sha256"] = json!("a".repeat(64));
                }
                Ok(row)
            });
            assert_eq!(result.unwrap_err().code, "stale_selection");
            let count: i64 = conn.query_row(
                "SELECT count(*) FROM pcb_trial_artifacts WHERE request_id=?1",
                [request],
                |r| r.get(0),
            )?;
            assert_eq!(count, 0);
            assert_eq!(load(&conn, project, request)?.status, "running");
        }
        finish(&store, project, &child, &second, |tx| {
            register(tx, &sid, &second)
        })?;
        let built = load(&conn, project, request)?;
        assert_eq!(candidate(&built, request)?["parent"], first["version"]);
        let input = Confirmation {
            submission_id: Uuid::new_v4().to_string(),
            project_id: project.into(),
            candidate_id: second["candidate_id"].as_str().unwrap().into(),
            manifest_sha256: second["version"]["manifest_sha256"]
                .as_str()
                .unwrap()
                .into(),
        };
        assert_eq!(
            select(&store, project, &sid, request, input, || unreachable!())?.0,
            StatusCode::CREATED
        );
        for table in ["pcb_trial_confirmations", "pcb_trial_lineage"] {
            assert!(
                conn.execute(
                    &format!("DELETE FROM {table} WHERE request_id=?1"),
                    [request]
                )
                .is_err()
            );
            assert!(
                conn.execute(
                    &format!("UPDATE {table} SET request_id=request_id WHERE request_id=?1"),
                    [request]
                )
                .is_err()
            );
        }
        Ok(())
    }
}
