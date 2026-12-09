use crate::{
    slicing::{Approval, ArtifactRecord, confirmed_archive, read_slice_artifact, sha},
    store::{Error, Result, Store},
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use uuid::Uuid;

#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct QueueSelection {
    slice_id: String,
    confirmation_id: String,
    receipt_sha256: String,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
struct FrozenBinding {
    selection: QueueSelection,
    approval: Approval,
    session_id: String,
    model_uid: String,
    cad_identity: Value,
    effective_config_sha256: String,
    artifacts: BTreeMap<String, ArtifactRecord>,
}

#[derive(Debug, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(crate) struct QueuePage {
    after: i64,
    limit: usize,
}

impl Default for QueuePage {
    fn default() -> Self {
        Self {
            after: 0,
            limit: 10,
        }
    }
}

struct QueueItem {
    sequence: i64,
    id: String,
    confirmation_id: String,
    binding: FrozenBinding,
    created_at: String,
    cancelled_at: Option<String>,
}

fn not_found() -> Error {
    Error::new(404, "not_found", "Queue item or artifact does not exist")
}

fn unavailable(message: impl Into<String>) -> Error {
    Error::new(409, "queue_archive_unavailable", message)
}

fn checked_binding(conn: &Connection, selection: QueueSelection) -> Result<FrozenBinding> {
    let archive = confirmed_archive(
        conn,
        &selection.slice_id,
        &selection.confirmation_id,
        &selection.receipt_sha256,
    )
    .map_err(|error| {
        if error.code == "slice_mismatch" {
            unavailable(error.message)
        } else {
            error
        }
    })?;
    let approval = archive.approval;
    let id = &approval.preview_id;
    let source = conn.query_row(
        "SELECT p.session_id,s.model_uid,b.cad_identity,b.manifest_sha256,p.sha256,p.stl,m.content,m.sha256
         FROM previews p JOIN sessions s ON s.id=p.session_id
         JOIN preview_snapshots b ON b.preview_id=p.id
         JOIN snapshot_artifacts m ON m.preview_id=p.id AND m.name='manifest.json'
         WHERE p.id=?1",
        [id],
        |r| Ok((
            r.get::<_, String>(0)?, r.get::<_, String>(1)?, r.get::<_, String>(2)?,
            r.get::<_, String>(3)?, r.get::<_, String>(4)?, r.get::<_, Vec<u8>>(5)?,
            r.get::<_, Vec<u8>>(6)?, r.get::<_, String>(7)?,
        )),
    )
    .optional()?
    .ok_or_else(|| unavailable("Approved CAD preview or its manifest is missing"))?;
    let (
        session_id,
        model_uid,
        identity,
        manifest_digest,
        stl_digest,
        stl,
        manifest,
        artifact_digest,
    ) = source;
    if approval.manifest_sha256 != manifest_digest
        || manifest_digest != artifact_digest
        || sha(&manifest) != manifest_digest
    {
        return Err(unavailable(
            "Approved CAD manifest differs from its original digest",
        ));
    }
    if approval.model_stl_sha256 != stl_digest || sha(&stl) != stl_digest {
        return Err(unavailable(
            "Approved CAD STL differs from its original digest",
        ));
    }
    let cad_identity = serde_json::from_str(&identity)
        .map_err(|_| unavailable("Approved CAD identity cannot be read"))?;
    let manifest: Value = serde_json::from_slice(&manifest)
        .map_err(|_| unavailable("Approved CAD manifest cannot be read"))?;
    if manifest["identity"] != cad_identity {
        return Err(unavailable(
            "Approved CAD identity differs from its manifest",
        ));
    }
    let config = archive
        .artifacts
        .get("effective-config.json")
        .ok_or_else(|| unavailable("Confirmed slice does not bind an effective configuration"))?;
    Ok(FrozenBinding {
        selection,
        approval,
        session_id,
        model_uid,
        cad_identity,
        effective_config_sha256: config.sha256.clone(),
        artifacts: archive.artifacts,
    })
}

fn read_item(conn: &Connection, id: &str) -> Result<QueueItem> {
    let (sequence, confirmation_id, binding, created_at, cancelled_at) = conn
        .query_row(
            "SELECT sequence,confirmation_id,binding,created_at,cancelled_at FROM print_queue WHERE id=?1",
            [id],
            |r| Ok((r.get(0)?, r.get(1)?, r.get::<_, String>(2)?, r.get(3)?, r.get(4)?)),
        )
        .optional()?
        .ok_or_else(not_found)?;
    Ok(QueueItem {
        sequence,
        id: id.to_owned(),
        confirmation_id,
        binding: serde_json::from_str(&binding)?,
        created_at,
        cancelled_at,
    })
}

impl QueueItem {
    fn verify_binding(&self, conn: &Connection) -> Result<()> {
        if self.confirmation_id != self.binding.selection.confirmation_id {
            return Err(unavailable(
                "Queue confirmation reference differs from its frozen binding",
            ));
        }
        let actual = checked_binding(conn, self.binding.selection.clone()).map_err(|error| {
            if error.status < 500 {
                unavailable(error.message)
            } else {
                error
            }
        })?;
        if actual != self.binding {
            return Err(unavailable(
                "Current archive or source identity differs from the frozen queue binding",
            ));
        }
        Ok(())
    }

    fn view(&self, availability: Result<()>) -> Result<Value> {
        let archive = match availability {
            Ok(()) => json!({"status":"verified","error":null}),
            Err(error) if error.code == "queue_archive_unavailable" => {
                json!({"status":"unavailable","error":{"code":error.code,"message":error.message}})
            }
            Err(error) => return Err(error),
        };
        let state = if self.cancelled_at.is_some() {
            "cancelled"
        } else if archive["status"] == "verified" {
            "pending"
        } else {
            "blocked"
        };
        Ok(json!({
            "id":self.id, "sequence":self.sequence, "state":state, "printable":state == "pending",
            "created_at":self.created_at, "cancelled_at":self.cancelled_at,
            "binding":self.binding, "archive":archive,
            "artifact_base_url":format!("/v1/print-queue/{}/artifacts/", self.id),
        }))
    }
}

impl Store {
    pub(crate) fn enqueue_print(&self, selection: QueueSelection) -> Result<(bool, Value)> {
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let binding = checked_binding(&tx, selection)?;
        let confirmation = &binding.selection.confirmation_id;
        let existing: Option<String> = tx
            .query_row(
                "SELECT id FROM print_queue WHERE confirmation_id=?1",
                [confirmation],
                |r| r.get(0),
            )
            .optional()?;
        let created = existing.is_none();
        let id = match existing {
            Some(id) => id,
            None => {
                let id = Uuid::new_v4().to_string();
                tx.execute(
                    "INSERT INTO print_queue(id,confirmation_id,binding) VALUES (?1,?2,?3)",
                    params![id, confirmation, serde_json::to_string(&binding)?],
                )?;
                id
            }
        };
        let item = read_item(&tx, &id)?;
        if item.binding != binding {
            return Err(unavailable(
                "Current archive or source identity differs from the frozen queue binding",
            ));
        }
        let response = item.view(Ok(()))?;
        tx.commit()?;
        Ok((created, response))
    }

    pub(crate) fn get_queue_item(&self, id: &str) -> Result<Value> {
        let mut conn = self.connection()?;
        let tx = conn.transaction()?;
        let item = read_item(&tx, id)?;
        item.view(item.verify_binding(&tx))
    }

    pub(crate) fn list_queue(&self, page: QueuePage) -> Result<Value> {
        if page.after < 0 || !(1..=20).contains(&page.limit) {
            return Err(Error::new(
                422,
                "bad_input",
                "Queue cursor requires after >= 0 and limit 1 to 20",
            ));
        }
        let mut conn = self.connection()?;
        let tx = conn.transaction()?;
        let mut stmt =
            tx.prepare("SELECT id FROM print_queue WHERE sequence>?1 ORDER BY sequence LIMIT ?2")?;
        let mut ids = stmt
            .query_map(params![page.after, page.limit + 1], |r| {
                r.get::<_, String>(0)
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        let has_more = ids.len() > page.limit;
        ids.truncate(page.limit);
        let mut entries = Vec::with_capacity(ids.len());
        let mut last = page.after;
        for id in ids {
            let item = read_item(&tx, &id)?;
            last = item.sequence;
            entries.push(item.view(item.verify_binding(&tx))?);
        }
        Ok(json!({"items":entries,"next_after":has_more.then_some(last)}))
    }

    pub(crate) fn cancel_queue_item(&self, id: &str) -> Result<Value> {
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        tx.execute(
            "UPDATE print_queue SET cancelled_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
             WHERE id=?1 AND cancelled_at IS NULL",
            [id],
        )?;
        let item = read_item(&tx, id)?;
        tx.commit()?;
        let tx = conn.transaction()?;
        item.view(item.verify_binding(&tx))
    }

    pub(crate) fn queue_artifact(&self, id: &str, name: &str) -> Result<(Vec<u8>, String, String)> {
        let mut conn = self.connection()?;
        let tx = conn.transaction()?;
        let item = read_item(&tx, id)?;
        if !item.binding.artifacts.contains_key(name) {
            return Err(not_found());
        }
        item.verify_binding(&tx)?;
        read_slice_artifact(&tx, &item.binding.selection.slice_id, name)
    }
}
