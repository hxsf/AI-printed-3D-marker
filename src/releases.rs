use crate::{
    slicing::{
        Approval, ArtifactRecord, confirmed_archive, read_slice_artifact, sha,
        verified_approved_preview,
    },
    snapshot::verify_source_inventory,
    store::{Error, Result, Store},
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use uuid::Uuid;

#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ReleaseSelection {
    semver: String,
    preview_id: String,
    manifest_sha256: String,
    slice_id: String,
    confirmation_id: String,
    receipt_sha256: String,
    sliced_3mf_sha256: String,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
struct ReleaseBinding {
    session_id: String,
    selection: ReleaseSelection,
    approval: Approval,
    cad_identity: Value,
    source_bundle_sha256: String,
    source_commit_id: Option<String>,
    model_3mf: ArtifactRecord,
}

#[derive(Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(crate) struct ReleasePage {
    before: Option<i64>,
    limit: usize,
}

impl Default for ReleasePage {
    fn default() -> Self {
        Self {
            before: None,
            limit: 20,
        }
    }
}

struct Release {
    sequence: i64,
    id: String,
    semver: String,
    preview_id: String,
    confirmation_id: String,
    created_at: String,
    binding: ReleaseBinding,
}

fn missing() -> Error {
    Error::new(404, "not_found", "Local release or preview does not exist")
}

fn conflict() -> Error {
    Error::new(
        409,
        "release_version_conflict",
        "This SemVer already identifies another local release",
    )
}

fn mismatch(message: impl Into<String>) -> Error {
    Error::new(409, "release_selection_mismatch", message)
}

fn unavailable(message: impl Into<String>) -> Error {
    Error::new(409, "release_archive_unavailable", message)
}

fn source_bundle(conn: &Connection, preview: &str, declared: &Value) -> Result<String> {
    let mut query = conn.prepare(
        "SELECT name,content,sha256 FROM snapshot_artifacts WHERE preview_id=?1 AND name GLOB 'source/*'"
    )?;
    let mut files = BTreeMap::new();
    let mut rows = query.query([preview])?;
    while let Some(row) = rows.next()? {
        let path: String = row.get(0)?;
        let content: Vec<u8> = row.get(1)?;
        let digest: String = row.get(2)?;
        if sha(&content) != digest {
            return Err(unavailable(format!(
                "Archived {path} differs from its SHA-256"
            )));
        }
        files.insert(path["source/".len()..].to_owned(), content);
    }
    verify_source_inventory(&files, declared).map_err(|error| unavailable(error.message))?;
    Ok(declared
        .as_str()
        .ok_or_else(|| unavailable("Missing frozen source digest"))?
        .to_owned())
}

fn checked_binding(
    conn: &Connection,
    session_id: String,
    selection: ReleaseSelection,
) -> Result<ReleaseBinding> {
    let preview_session: String = conn
        .query_row(
            "SELECT session_id FROM previews WHERE id=?1",
            [&selection.preview_id],
            |row| row.get(0),
        )
        .optional()?
        .ok_or_else(missing)?;
    if preview_session != session_id {
        return Err(mismatch("Selected preview belongs to a different session"));
    }
    let archive = confirmed_archive(
        conn,
        &selection.slice_id,
        &selection.confirmation_id,
        &selection.receipt_sha256,
    )
    .map_err(|error| match error.code {
        "queue_slice_unconfirmed" => Error::new(409, "release_slice_unconfirmed", error.message),
        "queue_confirmation_mismatch" => mismatch(error.message),
        "slice_mismatch" => unavailable(error.message),
        _ => error,
    })?;
    let approval = archive.approval;
    if approval.preview_id != selection.preview_id
        || approval.manifest_sha256 != selection.manifest_sha256
    {
        return Err(mismatch(
            "Confirmed slice does not match the selected CAD preview and manifest",
        ));
    }
    let model_3mf = archive
        .artifacts
        .get("sliced.3mf")
        .ok_or_else(|| unavailable("Confirmed receipt does not include a 3MF"))?
        .clone();
    if model_3mf.sha256 != selection.sliced_3mf_sha256 {
        return Err(mismatch("Confirmed 3MF differs from the selected SHA-256"));
    }
    let source = verified_approved_preview(conn, &approval).map_err(|error| {
        if error.code == "approved_preview_unavailable" {
            unavailable(error.message)
        } else {
            error
        }
    })?;
    let (brep, brep_sha256): (Vec<u8>, String) = conn.query_row(
        "SELECT content,sha256 FROM snapshot_artifacts WHERE preview_id=?1 AND name='model.brep'",
        [&selection.preview_id], |row| Ok((row.get(0)?, row.get(1)?)),
    ).optional()?.ok_or_else(|| unavailable("Archived model BREP is missing"))?;
    if source.cad_identity["geometry_sha256"] != brep_sha256 || sha(&brep) != brep_sha256 {
        return Err(unavailable(
            "Archived BREP differs from the CAD geometry digest",
        ));
    }
    let source_bundle_sha256 = source_bundle(
        conn,
        &selection.preview_id,
        &source.manifest["source"]["sha256"],
    )?;
    Ok(ReleaseBinding {
        session_id,
        selection,
        approval,
        cad_identity: source.cad_identity,
        source_bundle_sha256,
        // The current immutable producer contract has no verified Git source identity.
        source_commit_id: None,
        model_3mf,
    })
}

fn read_release(conn: &Connection, id: &str) -> Result<Release> {
    let (sequence, semver, preview_id, confirmation_id, created_at, binding) = conn.query_row(
        "SELECT sequence,semver,preview_id,confirmation_id,created_at,binding FROM local_releases WHERE id=?1",
        [id], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?, r.get::<_, String>(5)?)),
    ).optional()?.ok_or_else(missing)?;
    let binding: ReleaseBinding = serde_json::from_str(&binding)
        .map_err(|_| unavailable("Frozen release binding could not be read"))?;
    if binding.selection.semver != semver
        || binding.selection.preview_id != preview_id
        || binding.selection.confirmation_id != confirmation_id
    {
        return Err(unavailable(
            "Release references differ from the frozen binding",
        ));
    }
    Ok(Release {
        sequence,
        id: id.to_owned(),
        semver,
        preview_id,
        confirmation_id,
        created_at,
        binding,
    })
}

impl Release {
    fn view(&self) -> Value {
        json!({
            "id": self.id, "sequence": self.sequence, "semver": self.semver,
            "preview_id": self.preview_id, "confirmation_id": self.confirmation_id,
            "created_at": self.created_at, "binding": self.binding,
            "download_url": format!("/v1/releases/{}/3mf", self.id),
        })
    }
}

impl Store {
    pub(crate) fn publish_release(
        &self,
        session_id: String,
        selection: ReleaseSelection,
    ) -> Result<(bool, Value)> {
        if selection.semver.len() > 128 || semver::Version::parse(&selection.semver).is_err() {
            return Err(Error::new(
                422,
                "release_invalid_semver",
                "Use a SemVer such as 1.2.3 or 1.2.3-rc.1",
            ));
        }
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let existing: Option<String> = tx
            .query_row(
                "SELECT id FROM local_releases WHERE semver=?1",
                [&selection.semver],
                |row| row.get(0),
            )
            .optional()?;
        if let Some(id) = existing {
            let release = read_release(&tx, &id)?;
            if release.binding.session_id != session_id || release.binding.selection != selection {
                return Err(conflict());
            }
            let actual = checked_binding(&tx, session_id, selection)?;
            if actual != release.binding {
                return Err(unavailable(
                    "Current archive differs from the frozen release",
                ));
            }
            return Ok((false, release.view()));
        }

        let binding = checked_binding(&tx, session_id, selection)?;
        let version = &binding.selection;
        let id = Uuid::new_v4().to_string();
        tx.execute(
            "INSERT INTO local_releases(id,semver,preview_id,confirmation_id,binding) VALUES (?1,?2,?3,?4,?5)",
            params![id, version.semver, version.preview_id, version.confirmation_id, serde_json::to_string(&binding)?],
        )?;
        let response = read_release(&tx, &id)?.view();
        tx.commit()?;
        Ok((true, response))
    }

    pub(crate) fn list_releases(&self, page: ReleasePage) -> Result<Value> {
        if page.before.is_some_and(|before| before <= 0) || !(1..=50).contains(&page.limit) {
            return Err(Error::new(
                422,
                "bad_input",
                "Release cursor requires before > 0 and limit 1 to 50",
            ));
        }
        let conn = self.connection()?;
        let mut statement = conn.prepare(
            "SELECT id FROM local_releases WHERE (?1 IS NULL OR sequence<?1) ORDER BY sequence DESC LIMIT ?2",
        )?;
        let mut ids = statement
            .query_map(params![page.before, page.limit + 1], |row| {
                row.get::<_, String>(0)
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        let has_more = ids.len() > page.limit;
        ids.truncate(page.limit);
        let records = ids
            .into_iter()
            .map(|id| read_release(&conn, &id))
            .collect::<Result<Vec<_>>>()?;
        let next_before = records
            .last()
            .filter(|_| has_more)
            .map(|record| record.sequence);
        Ok(
            json!({"items": records.iter().map(Release::view).collect::<Vec<_>>(), "next_before": next_before}),
        )
    }

    pub(crate) fn get_release(&self, id: &str) -> Result<Value> {
        let conn = self.connection()?;
        Ok(read_release(&conn, id)?.view())
    }

    pub(crate) fn release_3mf(&self, id: &str) -> Result<(String, Vec<u8>, String, String)> {
        let mut conn = self.connection()?;
        let tx = conn.transaction()?;
        let release = read_release(&tx, id)?;
        let frozen = release.binding;
        // Keep the recheck and the byte read in the same snapshot transaction.
        let slice = frozen.selection.slice_id.clone();
        let expected = &frozen.model_3mf;
        let check = checked_binding(&tx, frozen.session_id.clone(), frozen.selection.clone())
            .map_err(|error| {
                if error.status < 500 {
                    unavailable(error.message)
                } else {
                    error
                }
            })?;
        if check != frozen {
            return Err(unavailable(
                "Current archive differs from the frozen release",
            ));
        }
        let (bytes, digest, media_type) = read_slice_artifact(&tx, &slice, "sliced.3mf")?;
        if digest != expected.sha256 || bytes.len() != expected.byte_length {
            return Err(unavailable(
                "Downloaded 3MF differs from the frozen release",
            ));
        }
        Ok((release.semver, bytes, digest, media_type))
    }
}
