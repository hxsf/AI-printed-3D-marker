//! The uploaded document goes only to the one private producer. The API
//! accepts its reconstructed root, never a client-supplied archive or path.
use super::{
    Host, Mode, Provider, projects,
    rect::{self, Binding},
    run, stale, submission_conflict,
};
use crate::{
    contract::SnapshotInput,
    snapshot::{self, hash},
    store::{Error, Result, Store, parse},
};
use axum::{
    Extension, Json,
    body::Bytes,
    extract::{Path, State, rejection::BytesRejection},
    http::{HeaderMap, StatusCode},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::Deserialize;
use serde_json::{Value, json};
use std::sync::{Arc, OnceLock};
use uuid::Uuid;

pub(super) fn uncertain() -> Error {
    Error::new(
        409,
        "selected_import_uncertain",
        "导入结果尚未确定，请刷新查看原会话。不会自动再次导入。",
    )
}
fn unsupported() -> Error {
    Error::new(
        422,
        "unsupported_fcstd",
        "无法从此文件重建受支持的单个矩形盲槽。",
    )
}
pub(super) fn blank(conn: &Connection, project: &str, sid: &str) -> Result<bool> {
    Ok(conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM sessions s JOIN project_sessions m ON s.id=m.session_id
         JOIN projects p ON p.project_id=m.project_id AND p.default_session_id=s.id
         WHERE s.id=?1 AND m.project_id=?2 AND json_extract(p.start,'$.kind')='blank'
         AND s.state='idle' AND s.input_revision=0 AND s.current_attempt_id IS NULL
         AND s.current_preview_id IS NULL
         AND NOT EXISTS(SELECT 1 FROM attempts WHERE session_id=s.id)
         AND NOT EXISTS(SELECT 1 FROM previews WHERE session_id=s.id))",
        params![sid, project],
        |r| r.get(0),
    )?)
}

pub(super) fn empty(conn: &Connection, project: &str, sid: &str) -> Result<bool> {
    Ok(blank(conn, project, sid)?
        && !conn.query_row(
            "SELECT EXISTS(SELECT 1 FROM conversation_messages WHERE session_id=?1)",
            [sid],
            |r| r.get::<_, bool>(0),
        )?)
}

pub(super) fn occupied(conn: &Connection, sid: &str) -> Result<bool> {
    Ok(conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM selected_imports WHERE session_id=?1 AND state!='rejected')",
        [sid],
        |r| r.get::<_, bool>(0),
    )?)
}

pub(super) fn available(conn: &Connection, project: &str, sid: &str) -> Result<bool> {
    Ok(empty(conn, project, sid)? && !occupied(conn, sid)?)
}

// Never infer ownership from the FreeCAD name or from a matching floor.
// Reconstruct the public fields from the actual frozen API/Git association.
pub(in crate::api) fn registered(conn: &Connection, sid: &str) -> Result<Option<Value>> {
    let row = conn.query_row(
        "SELECT i.project_id, i.submission_id, i.request_id, i.input_sha256, i.registration,
                p.id, p.input_revision, g.commit_id, s.cad_identity, s.manifest_sha256,
                f.sha256, r.sha256
         FROM selected_imports i JOIN previews p ON p.id=i.root_id AND p.session_id=i.session_id
         JOIN preview_snapshots s ON s.preview_id=p.id
         JOIN preview_source_commits g ON g.preview_id=p.id
         JOIN snapshot_artifacts f ON f.preview_id=p.id AND f.name='model.FCStd'
         JOIN snapshot_artifacts r ON r.preview_id=p.id AND r.name='readback.json'
         WHERE i.session_id=?1 AND i.state='ready' AND p.base_preview_id IS NULL",
        [sid], |r| {
            let ticket=Ticket{
                sid:sid.into(), project:r.get(0)?, submission:r.get(1)?,
                request:r.get(2)?, digest:r.get(3)?,
            };
            let preview=json!({"id":r.get::<_,String>(5)?,"input_revision":r.get::<_,i64>(6)?,
                "source_commit_id":r.get::<_,String>(7)?});
            let version=json!({"identity":parse(r.get(8)?)?,"manifest_sha256":r.get::<_,String>(9)?,
                "fcstd_sha256":r.get::<_,String>(10)?});
            Ok((ticket,parse(r.get(4)?)?,preview,version,r.get::<_,String>(11)?))
        }).optional()?;
    let Some((ticket, record, preview, version, readback)) = row else {
        return Ok(None);
    };
    let binding = Binding::read(&record["binding"])?;
    if !rect::identity(&version["identity"], &ticket.request, rect::KIND)
        || binding.input_sha256 != ticket.digest
        || record["version"] != version
        || record["readback_sha256"] != readback
        || preview["input_revision"] != 1
        || record["receipt"] != ticket.receipt(&preview, &version, &binding)
    {
        return Err(stale());
    }
    Ok(Some(record))
}

pub(super) fn verify_pick(conn: &Connection, sid: &str, pick: &Value) -> Result<()> {
    if !rect::dynamic(pick) {
        return if pick.get("binding").is_none() {
            Ok(())
        } else {
            Err(stale())
        };
    }
    let record = registered(conn, sid)?.ok_or_else(stale)?;
    let root = &record["receipt"]["selected_root"];
    let context = &pick["source_context"];
    let binding = Binding::read(&record["binding"])?;
    let anchor = serde_json::from_value(pick["anchor_mm"].clone()).map_err(|_| stale())?;
    if pick["session_id"] != sid
        || pick["binding"] != record["binding"]
        || pick["cad_identity"] != root["cad_identity"]
        || pick["manifest_sha256"] != root["manifest_sha256"]
        || pick["cad_reference"] != record["floor"]
        || pick["driver"]["value_mm"].as_f64() != Some(binding.depth())
        || context["base_preview_id"] != root["preview_id"]
        || context["source_commit_id"] != root["source_commit_id"]
        || context["expected_input_revision"] != root["input_revision"]
        || !binding.anchor(&anchor)
        || pick["normal"] != json!([0., 0., 1.])
    {
        return Err(stale());
    }
    Ok(())
}

pub(in crate::api) fn decorate(conn: &Connection, sid: &str, mut session: Value) -> Result<Value> {
    if let Some(root) = registered(conn, sid)? {
        session["selected_root"] = root["receipt"]["selected_root"].clone();
    }
    Ok(session)
}

#[derive(Clone)]
pub(super) struct Ticket {
    pub(super) project: String,
    pub(super) sid: String,
    pub(super) submission: String,
    pub(super) digest: String,
    pub(super) request: String,
}

pub(super) struct PreparedRoot {
    snapshot: snapshot::ValidatedSnapshot,
    version: Value,
    proof: Value,
    binding: Binding,
}
impl Ticket {
    fn reserve(&self, store: &Store, live: impl FnOnce() -> bool) -> Result<Option<Value>> {
        let mut db = store.connection()?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let prior = tx
            .query_row(
                "SELECT i.input_sha256,i.state,c.request_id IS NOT NULL
                 FROM selected_imports i LEFT JOIN selected_provider_calls c ON c.request_id=i.request_id
                 WHERE i.session_id=?1 AND i.submission_id=?2 AND i.project_id=?3",
                params![self.sid, self.submission, self.project],
                |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?, r.get::<_, bool>(2)?)),
            )
            .optional()?;
        if let Some((input, state, created)) = prior {
            // Creation hashes canonical specification bytes, never an FCStd.
            // An identical byte digest cannot turn a later PUT into its replay.
            if created || input != self.digest {
                return Err(submission_conflict());
            }
            return match state.as_str() {
                "ready" => Ok(Some(
                    registered(&tx, &self.sid)?.ok_or_else(stale)?["receipt"].clone(),
                )),
                "rejected" => Err(unsupported()),
                _ => Err(uncertain()),
            };
        }
        if !available(&tx, &self.project, &self.sid)? {
            return Err(stale());
        }
        if !live() {
            return Err(super::unavailable());
        }
        projects::admit_writer(store, &tx, &self.sid, false)?;
        self.insert(&tx)?;
        tx.commit()?;
        Ok(None)
    }

    pub(super) fn insert(&self, tx: &Connection) -> Result<()> {
        tx.execute(
            "INSERT INTO selected_imports(project_id,session_id,submission_id,request_id,input_sha256)
             VALUES (?1,?2,?3,?4,?5)",
            params![self.project, self.sid, self.submission, self.request, self.digest],
        )?;
        Ok(())
    }
    fn receipt(&self, preview: &Value, version: &Value, binding: &Binding) -> Value {
        json!({
            "submission_id":self.submission, "project_id":self.project, "session_id":self.sid,
            "selected_root":{
                "kind":rect::KIND, "input_sha256":self.digest, "preview_id":preview["id"],
                "source_commit_id":preview["source_commit_id"], "input_revision":preview["input_revision"],
                "manifest_sha256":version["manifest_sha256"], "cad_identity":version["identity"],
                "depth_mm":binding.depth(), "max_depth_mm":binding.maximum(), "floor_area_mm2":binding.area()
            }
        })
    }

    fn wire(&self, body: &Bytes) -> Result<Vec<u8>> {
        Ok(serde_json::to_vec(
            &json!({"kind":"import-pocket-v1","request_id":self.request,
           "project_id":self.project,"session_id":self.sid,"input_sha256":self.digest,
           "bytes_base64":STANDARD.encode(body)}),
        )?)
    }
    fn settle(
        &self,
        store: &Store,
        wire: &str,
        raw: &[u8],
        loaded: &OnceLock<String>,
        authorize: impl Fn() -> Result<()>,
    ) -> Result<Value> {
        let root = self.verify(store, wire, raw, None)?;
        let mut db = store.connection()?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        if !empty(&tx, &self.project, &self.sid)? {
            return Err(stale());
        }
        authorize()?;
        let (preview, receipt) = self.archive(store, &tx, root, false)?;
        authorize()?;
        // A failed commit disables the channel, never a fallback.
        loaded
            .set(preview["id"].as_str().ok_or_else(stale)?.to_owned())
            .map_err(|_| uncertain())?;
        tx.commit()?;
        Ok(receipt)
    }

    pub(super) fn verify(
        &self,
        store: &Store,
        wire: &str,
        raw: &[u8],
        expected: Option<&Binding>,
    ) -> Result<PreparedRoot> {
        if expected.is_some() {
            // No ambiguous nested member of a prepared creation can override
            // another, even inside the untyped version/snapshot metadata.
            let prepared = super::bridge::evidence(raw).map_err(|_| uncertain())?;
            if !prepared.is_object()
                || !prepared["snapshot"].is_object()
                || !prepared["result"].is_object()
            {
                return Err(uncertain());
            }
        }
        let reply: Reply = serde_json::from_slice(raw).map_err(|_| uncertain())?;
        if reply.wire_sha256 != wire {
            return Err(uncertain());
        }
        let version = match &reply.result {
            Outcome::Rejected { request_id, reason }
                if expected.is_none()
                    && request_id == &self.request
                    && reason == "unsupported_fcstd"
                    && reply.snapshot.is_none() =>
            {
                let changed = store.connection()?.execute(
                    "UPDATE selected_imports SET state='rejected'
                     WHERE request_id=?1 AND state='pending'",
                    [&self.request],
                )?;
                if changed != 1 {
                    return Err(uncertain());
                }
                return Err(unsupported());
            }
            Outcome::Prepared {
                request_id,
                input_sha256,
                version,
            } if request_id == &self.request
                && input_sha256 == &self.digest
                && version.as_object().map(|o| o.len()) == Some(3)
                && rect::identity(&version["identity"], &self.request, rect::KIND) =>
            {
                version
            }
            _ => return Err(uncertain()),
        };
        // The expensive file, mesh, source inventory and numerical checks run
        // outside the writer. The producer has already rebuilt the new file.
        let snapshot = snapshot::validate(reply.snapshot.ok_or_else(uncertain)?)?;
        let proof = rect::artifact_json(&snapshot, "provenance.json")?;
        let binding = Binding::read(&proof["binding"])?;
        if binding.input_sha256 != self.digest || expected.is_some_and(|b| *b != binding) {
            return Err(uncertain());
        }
        binding.check_root(&snapshot, version, &proof)?;
        Ok(PreparedRoot {
            snapshot,
            version: version.clone(),
            proof,
            binding,
        })
    }

    pub(super) fn archive(
        &self,
        store: &Store,
        tx: &rusqlite::Transaction<'_>,
        root: PreparedRoot,
        created: bool,
    ) -> Result<(Value, Value)> {
        let PreparedRoot {
            snapshot,
            version,
            proof,
            binding,
        } = root;
        if !tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM selected_imports
               WHERE request_id=?1 AND project_id=?2 AND session_id=?3 AND submission_id=?4
               AND input_sha256=?5 AND state='pending')",
            params![
                self.request,
                self.project,
                self.sid,
                self.submission,
                self.digest
            ],
            |r| r.get::<_, bool>(0),
        )? {
            return Err(stale());
        }
        projects::admit_writer(store, tx, &self.sid, false)?;
        let preview = store.archive_pocket_in(tx, &self.sid, &snapshot, created)?;
        let receipt = self.receipt(&preview, &version, &binding);
        let record = json!({"binding":binding,"version":version,"receipt":receipt,
            "source_sha256":snapshot.manifest["source"]["sha256"],
            "readback_sha256":snapshot.manifest["artifacts"]["readback.json"]["sha256"],
            "floor":proof["pocket_floor_reference"]});
        if tx.execute(
            "UPDATE selected_imports SET state='ready',root_id=?1,registration=?2
            WHERE request_id=?3 AND state='pending'",
            params![preview["id"].as_str(), record.to_string(), self.request],
        )? != 1
            || registered(tx, &self.sid)?.as_ref() != Some(&record)
        {
            return Err(stale());
        }
        Ok((preview, receipt))
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Reply {
    wire_sha256: String,
    result: Outcome,
    #[serde(default, deserialize_with = "present_snapshot")]
    snapshot: Option<SnapshotInput>,
}

#[derive(Deserialize)]
#[serde(tag = "status", rename_all = "snake_case", deny_unknown_fields)]
enum Outcome {
    Rejected {
        request_id: String,
        reason: String,
    },
    Prepared {
        request_id: String,
        input_sha256: String,
        version: Value,
    },
}

// An explicit null or malformed snapshot is never a controlled rejection.
fn present_snapshot<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> std::result::Result<Option<SnapshotInput>, D::Error> {
    SnapshotInput::deserialize(deserializer).map(Some)
}

pub(super) fn same_origin(h: &HeaderMap) -> bool {
    // Origin-less local CLI requests are authenticated too. A browser's
    // Origin and Fetch Metadata, when present, must both be same-origin.
    let Some(host) = h.get("host").and_then(|x| x.to_str().ok()) else {
        return false;
    };
    let Ok(authority) = host.parse::<axum::http::uri::Authority>() else {
        return false;
    };
    matches!(authority.host(), "127.0.0.1" | "localhost")
        && !host.contains('@')
        && h.get_all("host").iter().count() == 1
        && h.get_all("origin").iter().count() <= 1
        && h.get("origin")
            .is_none_or(|v| v.as_bytes() == format!("http://{host}").as_bytes())
        && h.get_all("sec-fetch-site").iter().count() <= 1
        && h.get_all("sec-fetch-site")
            .iter()
            .all(|v| v == "same-origin")
}

pub(super) async fn upload(
    State(store): State<Arc<Store>>,
    Extension(host): Extension<Arc<Host>>,
    Extension(provider): Extension<Provider>,
    Path((sid, submission)): Path<(String, String)>,
    headers: HeaderMap,
    body: std::result::Result<Bytes, BytesRejection>,
) -> Result<(StatusCode, Json<Value>)> {
    if host.create || host.continuation == Some(super::continuation::Mode::Resume) {
        return Err(super::unavailable());
    }
    if !host.import || !matches!(&host.mode,Mode::Responses(expected) if *expected==sid) {
        return Err(super::agent::disabled());
    }
    if !same_origin(&headers) {
        return Err(Error::new(
            403,
            "provider_locked",
            "仅允许从当前本机工作台导入。",
        ));
    }
    provider.for_trial(&headers)?;
    if !Uuid::parse_str(&submission).is_ok_and(|id| id.to_string() == submission) {
        return Err(Error::invalid("Expected a canonical submission UUID"));
    }
    if headers.get_all("content-type").iter().count() != 1
        || headers["content-type"] != "application/x-extension-fcstd"
        || headers.contains_key("content-encoding")
    {
        return Err(Error::new(
            415,
            "fcstd_media_type",
            "请单独发送一个 FCStd 文件。",
        ));
    }
    let body = body.map_err(|e| {
        if e.status() == StatusCode::PAYLOAD_TOO_LARGE {
            Error::new(413, "fcstd_too_large", "单个 FCStd 文件最多 32 KiB。")
        } else {
            unsupported()
        }
    })?;
    let digest = hash(&body);
    if body.is_empty()
        || headers.get_all("x-content-sha256").iter().count() != 1
        || headers["x-content-sha256"].as_bytes() != digest.as_bytes()
    {
        return Err(unsupported());
    }
    let ticket = Ticket {
        project: host.project_id.clone(),
        sid,
        submission,
        digest,
        request: Uuid::new_v4().to_string(),
    };
    // A lost PUT response must not cancel registration or cause a second handoff.
    tokio::spawn(async move {
        let _leader = host
            .enter(
                &ticket.sid,
                &format!("import/{}", ticket.submission),
                &ticket.digest,
            )
            .await?;
        let channel = host.bridge.as_ref().ok_or_else(super::unavailable)?;
        provider.for_trial(&headers)?;
        let slot = channel.registration.clone();
        let live = channel.available() && channel.loaded.get().is_none();
        let reservation = ticket.clone();
        let (receipt, _registration) = run(store.clone(), move |s| {
            let mut permit = None;
            let receipt = reservation.reserve(s, || {
                permit = slot.try_acquire_owned().ok();
                live && permit.is_some()
            })?;
            Ok((receipt, permit))
        })
        .await?;
        if let Some(receipt) = receipt {
            return Ok((StatusCode::OK, Json(receipt)));
        }
        let raw = ticket.wire(&body)?;
        drop(body);
        let wire = hash(&raw);
        let reply = channel.import(raw).await?;
        let loaded = channel.loaded.clone();
        let settled = run(store, move |s| {
            ticket.settle(s, &wire, &reply, &loaded, || {
                provider.for_trial(&headers).map(drop)
            })
        })
        .await;
        match settled {
            Ok(receipt) => Ok((StatusCode::CREATED, Json(receipt))),
            Err(e) if e.code == "unsupported_fcstd" => Err(e),
            Err(_) => {
                // A producer with an unregistered model must never receive an edit.
                channel.disable();
                Err(uncertain())
            }
        }
    })
    .await
    .map_err(|_| uncertain())?
}

#[cfg(test)]
mod tests {
    use super::*;

    fn blank() -> Result<(tempfile::TempDir, Store, Ticket)> {
        let dir = tempfile::tempdir()?;
        let store = Store::open(dir.path().to_owned())?;
        let ticket = Ticket {
            sid: store.create_session()?["id"].as_str().unwrap().into(),
            project: Uuid::new_v4().to_string(),
            submission: Uuid::new_v4().to_string(),
            request: Uuid::new_v4().to_string(),
            digest: hash(b"fixture"),
        };
        {
            let mut conn = store.connection()?;
            let tx = conn.transaction()?;
            tx.execute(
                "INSERT INTO projects(project_id,name,default_session_id,start)
                 VALUES (?1,'fixture',?2,json_object('kind','blank'))",
                params![ticket.project, ticket.sid],
            )?;
            tx.execute(
                "INSERT INTO project_sessions(project_id,session_id,submission_id)
                 VALUES (?1,?2,'fixture')",
                params![ticket.project, ticket.sid],
            )?;
            tx.commit()?;
        }
        Ok((dir, store, ticket))
    }

    #[test]
    fn selected_import_cold_reservation_is_not_reclaimed() -> Result<()> {
        let (dir, store, ticket) = blank()?;
        assert!(ticket.reserve(&store, || true)?.is_none());
        let wire = hash(&ticket.wire(&Bytes::from_static(b"fixture"))?);
        for (id, digest) in [
            (Uuid::new_v4().to_string(), wire.clone()),
            (ticket.request.clone(), hash(b"other")),
        ] {
            let reply = json!({"wire_sha256":digest, "result":{"request_id":id,
                    "status":"rejected","reason":"unsupported_fcstd"}});
            let error = ticket
                .settle(
                    &store,
                    &wire,
                    &serde_json::to_vec(&reply)?,
                    &OnceLock::new(),
                    || Ok(()),
                )
                .unwrap_err();
            assert_eq!(error.code, "selected_import_uncertain");
        }
        drop(store);
        let reopened = Store::open(dir.path().to_owned())?;
        let mut next = ticket.clone();
        next.request = Uuid::new_v4().to_string();
        assert_eq!(
            next.reserve(&reopened, || true).unwrap_err().code,
            "selected_import_uncertain"
        );
        next.digest = hash(b"changed");
        assert_eq!(
            next.reserve(&reopened, || true).unwrap_err().code,
            "submission_conflict"
        );
        next.submission = Uuid::new_v4().to_string();
        assert_eq!(
            next.reserve(&reopened, || true).unwrap_err().code,
            "stale_selection"
        );
        let db = reopened.connection()?;
        assert!(!available(&db, &ticket.project, &ticket.sid)?);
        assert!(registered(&db, &ticket.sid)?.is_none());
        assert!(db.execute("DELETE FROM selected_imports", []).is_err());
        assert!(
            db.execute("UPDATE selected_imports SET input_sha256=?1", [next.digest])
                .is_err()
        );
        assert!(empty(&db, &ticket.project, &ticket.sid)?);
        Ok(())
    }

    #[test]
    fn selected_import_controlled_rejection_permits_only_a_fresh_request() -> Result<()> {
        let (_dir, store, mut ticket) = blank()?;
        assert!(ticket.reserve(&store, || false).is_err());
        let mut wrong = ticket.clone();
        wrong.project = Uuid::new_v4().to_string();
        assert!(wrong.reserve(&store, || true).is_err());
        assert!(ticket.reserve(&store, || true)?.is_none());
        let wire = hash(&ticket.wire(&Bytes::from_static(b"fixture"))?);
        let reply = json!({"wire_sha256":wire,"result":{"request_id":ticket.request,
                "status":"rejected","reason":"unsupported_fcstd"}});
        let error = ticket
            .settle(
                &store,
                &wire,
                &serde_json::to_vec(&reply)?,
                &OnceLock::new(),
                || Ok(()),
            )
            .unwrap_err();
        assert_eq!(error.code, "unsupported_fcstd");
        assert_eq!(
            ticket.reserve(&store, || true).unwrap_err().code,
            "unsupported_fcstd"
        );
        assert!(
            store
                .connection()?
                .execute("UPDATE selected_imports SET state='pending'", [])
                .is_err()
        );
        ticket.request = Uuid::new_v4().to_string();
        ticket.submission = Uuid::new_v4().to_string();
        assert!(ticket.reserve(&store, || true)?.is_none());
        Ok(())
    }

    #[test]
    fn selected_import_origin_and_maximum_wire() -> Result<()> {
        let mut h = HeaderMap::new();
        h.insert("host", "127.0.0.1:9080".parse().unwrap());
        h.insert("origin", "http://127.0.0.1:9080".parse().unwrap());
        assert!(same_origin(&h));
        for value in ["null", "http://localhost:9080", "http://127.0.0.1:9081"] {
            let mut bad = h.clone();
            bad.insert("origin", value.parse().unwrap());
            assert!(!same_origin(&bad));
        }
        h.append("origin", "http://127.0.0.1:9080".parse().unwrap());
        assert!(!same_origin(&h));
        h.remove("origin");
        h.insert("host", "untrusted.example:9080".parse().unwrap());
        assert!(!same_origin(&h));

        let (_dir, _store, mut ticket) = blank()?;
        let body = Bytes::from(vec![0x45; 32768]);
        ticket.digest = hash(&body);
        let wire = ticket.wire(&body)?;
        assert!(wire.len() < 65536);
        let job: Value = serde_json::from_slice(&wire)?;
        assert_eq!(job.as_object().unwrap().len(), 6);
        assert_eq!(job["input_sha256"], hash(&body));
        assert_eq!(job["bytes_base64"], STANDARD.encode(body));
        Ok(())
    }
}
