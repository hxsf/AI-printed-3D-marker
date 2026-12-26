//! The sole native export is the exact child in a private pocket receipt.
//! Treat the originals as opaque SQLite bytes. Never consult a producer path.
use super::{Host, Trial, current_root, history, import, linked_job, load, rect, stale};
use crate::{
    api::{Body, run},
    provider::Provider,
    snapshot::{hash, verify_file},
    store::{Error, Result, Store},
};
use axum::{
    Extension,
    extract::{Path, RawQuery, State, rejection::PathRejection},
    http::{HeaderMap, header},
    response::{IntoResponse, Response},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Deserializer, de::Error as _};
use serde_json::{Value, json, value::RawValue};
use std::sync::Arc;
use uuid::Uuid;

const NAME: &str = "model.FCStd";
const MEDIA: &str = "application/octet-stream";
const FILE_MAX: usize = 32_768;
const MANIFEST_MAX: usize = 65_536;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Envelope {
    schema: String,
    manifest_base64: String,
    fcstd_base64: String,
}

// Only absence opts into the legacy four-file format. A null, positional
// array, duplicate key or partial object is a failed registration.
pub(super) fn packet<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> std::result::Result<Option<Envelope>, D::Error> {
    let raw = <&RawValue>::deserialize(deserializer)?;
    if !raw.get().starts_with('{') {
        return Err(D::Error::custom("Expected native evidence"));
    }
    serde_json::from_str(raw.get())
        .map(Some)
        .map_err(D::Error::custom)
}

fn decode(encoded: &str, limit: usize) -> Result<Vec<u8>> {
    if encoded.is_empty() || encoded.len() > limit.div_ceil(3) * 4 {
        return Err(stale());
    }
    let bytes = STANDARD.decode(encoded).map_err(|_| stale())?;
    if !(1..=limit).contains(&bytes.len()) {
        return Err(stale());
    }
    Ok(bytes)
}

pub(super) struct Archive {
    pub(super) manifest: Vec<u8>,
    pub(super) content: Vec<u8>,
}

impl Envelope {
    // bridge::verify has verified the seven actual files against result,
    // including the readback hash, floor, removed region and request mark.
    pub(super) fn verify(
        &self,
        job: &Value,
        result: &Value,
        proof: &Value,
        files: &Value,
    ) -> Result<Archive> {
        let pick = &job["inspection"];
        if self.schema != "rect-pocket-native/v1"
            || job.get("origin").is_some() != (job["kind"] == super::continuation::KIND)
            || proof["mark"]["inspection"]["binding"] != pick["binding"]
        {
            return Err(stale());
        }
        let archive = Archive {
            manifest: decode(&self.manifest_base64, MANIFEST_MAX)?,
            content: decode(&self.fcstd_base64, FILE_MAX)?,
        };
        let manifest = archive.check(
            pick,
            &result["version"],
            &result["parent"],
            if job["kind"] == super::continuation::KIND {
                &job["parent_archive"]["root_version"]
            } else {
                &result["parent"]
            },
            result["after_mm"].as_f64().ok_or_else(stale)?,
        )?;
        let sent = files.as_object().ok_or_else(stale)?;
        if sent.len() != 7
            || (job["kind"] == super::continuation::KIND
                && (result["artifacts"].as_object().map(|a| a.len()) != Some(8)
                    || !result["artifacts"]["section/section.json"].is_object()
                    || result["artifacts"]["section/section.json"]
                        != manifest["artifacts"]["section/section.json"]))
            || sent
                .keys()
                .any(|k| manifest["artifacts"][k] != result["artifacts"][k])
        {
            return Err(stale());
        }
        Ok(archive)
    }
}

impl Archive {
    fn check(
        &self,
        pick: &Value,
        version: &Value,
        parent: &Value,
        root: &Value,
        after: f64,
    ) -> Result<Value> {
        if !(1..=MANIFEST_MAX).contains(&self.manifest.len())
            || !(1..=FILE_MAX).contains(&self.content.len())
            || version["manifest_sha256"] != hash(&self.manifest)
            || version["identity"]["version"] != rect::CHILD
            || !rect::dynamic(pick)
            || root["identity"] != pick["cad_identity"]
            || root["manifest_sha256"] != pick["manifest_sha256"]
            || version["fcstd_sha256"] == root["fcstd_sha256"]
            || (parent != root
                && (parent["identity"]["version"] != rect::CHILD
                    || parent["identity"]["model_uid"] != root["identity"]["model_uid"]
                    || parent["fcstd_sha256"] == root["fcstd_sha256"]))
            || !rect::digest(&parent["fcstd_sha256"])
            || version["fcstd_sha256"] == parent["fcstd_sha256"]
            || version["fcstd_sha256"] == pick["binding"]["input_sha256"]
        {
            return Err(stale());
        }
        let manifest = super::bridge::evidence(&self.manifest).map_err(|_| stale())?;
        let files = &manifest["artifacts"];
        if manifest["identity"] != version["identity"]
            || manifest["base_preview_id"] != parent["identity"]["preview_id"]
            || files["model.brep"]["sha256"] != version["identity"]["geometry_sha256"]
            || files[NAME]["sha256"] != version["fcstd_sha256"]
        {
            return Err(stale());
        }
        verify_file(&self.content, &files[NAME], NAME).map_err(|_| stale())?;
        rect::Binding::read(&pick["binding"])?.check_child_manifest(&manifest, after)?;
        Ok(manifest)
    }

    fn descriptor(&self) -> Value {
        json!({"name":NAME, "media_type":MEDIA, "byte_length":self.content.len(), "sha256":hash(&self.content)})
    }

    pub(super) fn store(self, conn: &Connection, request: &str, candidate: &str) -> Result<Value> {
        let descriptor = self.descriptor();
        conn.execute(
            "INSERT INTO pcb_trial_native_files
             (request_id,candidate_id,manifest_sha256,manifest,sha256,content) VALUES (?1,?2,?3,?4,?5,?6)",
            params![request, candidate, hash(&self.manifest), self.manifest,
                descriptor["sha256"].as_str(), self.content],
        )?;
        Ok(descriptor)
    }
}

// Recheck the retained parent locally. Its FCStd is only identity evidence,
// never a substitute for the child returned to the caller.
pub(super) fn frozen_parent(conn: &Connection, sid: &str) -> Result<Value> {
    let root = import::registered(conn, sid)?.ok_or_else(stale)?;
    let preview = &root["receipt"]["selected_root"]["preview_id"];
    let parent = &root["version"];
    let read = |name: &str, expected: &Value| -> Result<Vec<u8>> {
        let bytes: Vec<u8> = conn
            .query_row(
                "SELECT content FROM snapshot_artifacts WHERE preview_id=?1 AND name=?2 AND sha256=?3
                     AND typeof(content)='blob'",
                params![preview.as_str(), name, expected.as_str()],
                |r| r.get(0),
            )
            .optional()?
            .ok_or_else(stale)?;
        if *expected != hash(&bytes) {
            return Err(stale());
        }
        Ok(bytes)
    };
    // Continuations defer the geometric query until the proposal is valid.
    // Check the stored inputs to that query before authorizing the call.
    let manifest = super::bridge::evidence(&read("manifest.json", &parent["manifest_sha256"])?)
        .map_err(|_| stale())?;
    read(NAME, &parent["fcstd_sha256"])?;
    read("readback.json", &root["readback_sha256"])?;
    read("model.brep", &parent["identity"]["geometry_sha256"])?;
    read(
        "geometry-index.json",
        &manifest["artifacts"]["geometry-index.json"]["sha256"],
    )?;
    Ok(parent.clone())
}

// Read the exact immutable row identified by the trial. Rehash the original
// manifest bytes, not a re-serialization or a hash of the parent manifest.
// Return that archive together with its already checked frozen root version.
pub(super) fn recorded(
    conn: &Connection,
    trial: &Trial,
    request: &str,
    item: &Value,
) -> Result<(Archive, Value)> {
    let descriptor = &item["native_file"];
    let archive = conn
        .query_row(
            "SELECT manifest,content FROM pcb_trial_native_files
          WHERE request_id=?1 AND candidate_id=?2 AND manifest_sha256=?3 AND sha256=?4
          AND typeof(content)='blob' AND length(content) BETWEEN 1 AND ?5
          AND typeof(manifest)='blob' AND length(manifest) BETWEEN 1 AND ?6",
            params![
                request,
                item["candidate_id"].as_str(),
                item["manifest_sha256"].as_str(),
                descriptor["sha256"].as_str(),
                FILE_MAX,
                MANIFEST_MAX
            ],
            |r| {
                Ok(Archive {
                    manifest: r.get(0)?,
                    content: r.get(1)?,
                })
            },
        )
        .optional()?
        .ok_or_else(stale)?;
    // A restored parent has already checked the same frozen root and
    // rehashed its assets in this read snapshot. Do not rehash R at each hop.
    let root = match &trial.continuation {
        Some(parent) => parent.archive["root_version"].clone(),
        None => frozen_parent(conn, &trial.sid)?,
    };
    let parent = trial
        .continuation
        .as_ref()
        .map_or(&root, super::continuation::Parent::version);
    if item["request_id"] != request
        || item["candidate_id"] != item["identity"]["preview_id"]
        || item["parent"]["identity"] != parent["identity"]
        || item["parent"]["manifest_sha256"] != parent["manifest_sha256"]
        || archive.descriptor() != *descriptor
    {
        return Err(stale());
    }
    let version = json!({"identity":item["identity"],"manifest_sha256":item["manifest_sha256"],
                         "fcstd_sha256":descriptor["sha256"]});
    let manifest = archive.check(
        &trial.inspection,
        &version,
        parent,
        &root,
        item["after_mm"].as_f64().ok_or_else(stale)?,
    )?;
    for file in item["artifacts"].as_array().ok_or_else(stale)? {
        let entry = &manifest["artifacts"][file["name"].as_str().ok_or_else(stale)?];
        if entry["sha256"] != file["sha256"] || entry["bytes"] != file["byte_length"] {
            return Err(stale());
        }
    }
    Ok((archive, root))
}

pub(super) fn review(
    conn: &Connection,
    project: &str,
    trial: &Trial,
    request: &str,
    item: &Value,
) -> Result<(Archive, Value)> {
    current_root(
        conn,
        project,
        &trial.sid,
        &trial.inspection["source_context"],
        trial.inspection["manifest_sha256"]
            .as_str()
            .ok_or_else(stale)?,
    )?;
    linked_job(conn, project, request, trial)?;
    history::verify_registered(conn, project, trial, request, item)?;
    recorded(conn, trial, request, item)
}

pub(super) fn authorize(
    host: &Host,
    provider: &Provider,
    sid: &str,
    headers: &HeaderMap,
) -> Result<()> {
    if !host.native_scope(sid) {
        return Err(Error::missing());
    }
    if !import::same_origin(headers) {
        return Err(Error::new(
            403,
            "provider_locked",
            "仅允许从当前本机工作台访问候选。",
        ));
    }
    provider.authorize_native(headers)
}

fn canonical(s: &str) -> bool {
    Uuid::parse_str(s).is_ok_and(|id| id.to_string() == s)
}

pub(super) fn check_receipt(receipt: &Value, project: &str, sid: &str, item: &Value) -> Result<()> {
    if receipt.as_object().map(|v| v.len()) != Some(9)
        || receipt["status"] != "confirmed"
        || receipt["write_supported"] != false
        || receipt["project_id"] != project
        || receipt["session_id"] != sid
        || receipt["request_id"] != item["request_id"]
        || receipt["candidate_id"] != item["candidate_id"]
        || receipt["manifest_sha256"] != item["manifest_sha256"]
        || !receipt["confirmation_id"].as_str().is_some_and(canonical)
        || !receipt["submission_id"].as_str().is_some_and(canonical)
        || receipt["confirmation_id"] == receipt["submission_id"]
    {
        return Err(stale());
    }
    Ok(())
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Download {
    project_id: String,
    candidate_id: String,
    manifest_sha256: String,
    confirmation_id: String,
    native_sha256: String,
}

fn read(
    store: &Store,
    project: &str,
    sid: &str,
    request: &str,
    input: &Download,
) -> Result<Vec<u8>> {
    let mut conn = store.connection()?;
    let tx = conn.transaction()?;
    let trial = load(&tx, project, request)?;
    if trial.sid != sid || trial.status != "preview_only" || !rect::dynamic(&trial.inspection) {
        return Err(Error::missing());
    }
    let item = history::candidate(&trial, request)?;
    if item.get("native_file").is_none() {
        return Err(Error::missing());
    }
    if input.project_id != project
        || item["candidate_id"] != input.candidate_id
        || item["manifest_sha256"] != input.manifest_sha256
        || item["native_file"]["sha256"] != input.native_sha256
    {
        return Err(stale());
    }
    let receipt = history::receipt(&tx, sid, request)?.ok_or_else(stale)?;
    check_receipt(&receipt, project, sid, item)?;
    if receipt["confirmation_id"] != input.confirmation_id {
        return Err(stale());
    }
    let (archive, _) = review(&tx, project, &trial, request, item)?;
    tx.commit()?;
    Ok(archive.content)
}

pub(super) async fn download(
    State(store): State<Arc<Store>>,
    Extension(host): Extension<Arc<Host>>,
    Extension(provider): Extension<Provider>,
    path: std::result::Result<Path<(String, String)>, PathRejection>,
    RawQuery(query): RawQuery,
    headers: HeaderMap,
    Body(raw): Body<Box<RawValue>>,
) -> Result<Response> {
    let Path((sid, request)) = path.map_err(|_| Error::missing())?;
    authorize(&host, &provider, &sid, &headers)?;
    if !canonical(&request) {
        return Err(Error::missing());
    }
    // Accept one JSON object only. Reject positional arrays and preserve
    // duplicate keys until the strict struct deserializer checks them.
    if query.is_some()
        || headers.get_all(header::CONTENT_TYPE).iter().count() != 1
        || !raw.get().starts_with('{')
    {
        return Err(Error::invalid("Expected a native download object"));
    }
    let input: Download =
        serde_json::from_str(raw.get()).map_err(|_| Error::invalid("Invalid native download"))?;
    let filename = format!("attachment; filename=\"candidate-{request}.FCStd\"");
    let etag = format!("\"{}\"", input.native_sha256);
    let content = run(store, move |s| {
        read(s, &host.project_id, &sid, &request, &input)
    })
    .await?;
    Ok((
        [
            (header::CONTENT_TYPE, MEDIA),
            (header::CONTENT_DISPOSITION, &filename),
            (header::ETAG, &etag),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
        ],
        content,
    )
        .into_response())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn selected_native_base64_limits_cover_equal_encoded_lengths() -> Result<()> {
        for limit in [MANIFEST_MAX, FILE_MAX] {
            let bytes = vec![0xab; limit];
            let encoded = STANDARD.encode(&bytes);
            assert_eq!(decode(&encoded, limit)?, bytes);
            let too_many = STANDARD.encode(vec![0; limit + 1]);
            assert_eq!(encoded.len(), too_many.len());
            assert!(decode(&too_many, limit).is_err());
            assert!(decode(&"A".repeat(encoded.len() + 4), limit).is_err());
        }
        for invalid in ["", "YQ", "YQ==\n", "YQ== ", "YQ==YQ==", "YQ__", "YR=="] {
            assert!(decode(invalid, FILE_MAX).is_err());
        }
        assert_eq!(decode("YQ==", 1)?, b"a");
        Ok(())
    }

    #[test]
    fn selected_native_child_binds_raw_manifest_parent_and_file() -> Result<()> {
        let parent = json!({
            "identity":{"preview_id":"parent","version":rect::KIND},
            "manifest_sha256":hash(b"parent manifest"), "fcstd_sha256":hash(b"parent file"),
        });
        let pick = json!({
            "cad_identity":parent["identity"], "manifest_sha256":parent["manifest_sha256"],
            "binding":{"kind":rect::KIND,"input_sha256":hash(b"input"),"chain_sha256":hash(b"chain"),
                       "dims100":[6600,4200,900,2700,1700,1900,1200,325]}
        });
        let manifest = json!({
            "schema":"cad-sample-snapshot/v1",
            "identity":{"preview_id":"child","version":rect::CHILD,"geometry_sha256":hash(b"shape")},
            "base_preview_id":"parent", "parameters":{"units":"mm","pocket_depth_mm":4.75},
            "units":{"CAD":"mm","STL":"mm","GLB":"m"}, "volume_mm3":23865,
            "bbox_mm":{"min":[0,0,-9],"max":[66,42,0]},
            "source":{"path":"../source","sha256":hash(b"source")},
            "artifacts":{"model.FCStd":{"bytes":5,"sha256":hash(b"child")},
                         "model.brep":{"bytes":5,"sha256":hash(b"shape")}}
        });
        let mut archive = Archive {
            manifest: serde_json::to_vec_pretty(&manifest)?,
            content: b"child".to_vec(),
        };
        let mut version = json!({"identity":manifest["identity"],"manifest_sha256":hash(&archive.manifest),
                                 "fcstd_sha256":hash(&archive.content)});
        assert_eq!(
            archive.check(&pick, &version, &parent, &parent, 4.75)?,
            manifest
        );
        archive.manifest = serde_json::to_vec(&manifest)?;
        assert!(
            archive
                .check(&pick, &version, &parent, &parent, 4.75)
                .is_err()
        );
        for (path, bad) in [
            ("/base_preview_id", json!("api-root-uuid")),
            ("/identity/preview_id", json!("sibling")),
            ("/parameters/pocket_depth_mm", json!(3.25)),
            ("/volume_mm3", json!(24207)),
            ("/artifacts/model.FCStd/bytes", json!(6)),
            ("/artifacts/model.FCStd/sha256", json!(hash(b"other"))),
            ("/artifacts/model.brep/sha256", json!(hash(b"other"))),
        ] {
            let mut other = manifest.clone();
            *other.pointer_mut(path).unwrap() = bad;
            archive.manifest = serde_json::to_vec(&other)?;
            version["manifest_sha256"] = json!(hash(&archive.manifest));
            assert!(
                archive
                    .check(&pick, &version, &parent, &parent, 4.75)
                    .is_err(),
                "{path}"
            );
        }
        // Even mutually consistent evidence may never return the original or parent.
        for bytes in [b"input".as_slice(), b"parent file"] {
            let mut other = manifest.clone();
            other["artifacts"][NAME] = json!({"sha256":hash(bytes),"bytes":bytes.len()});
            archive.manifest = serde_json::to_vec(&other)?;
            archive.content = bytes.to_vec();
            version["manifest_sha256"] = json!(hash(&archive.manifest));
            version["fcstd_sha256"] = json!(hash(bytes));
            assert!(
                archive
                    .check(&pick, &version, &parent, &parent, 4.75)
                    .is_err()
            );
        }
        Ok(())
    }

    #[test]
    fn selected_native_receipt_is_bound_to_exact_child_and_server_id() -> Result<()> {
        let item =
            json!({"candidate_id":"child","manifest_sha256":hash(b"child"),"request_id":"request"});
        let mut receipt = item.clone();
        receipt["confirmation_id"] = json!(Uuid::new_v4().to_string());
        receipt["submission_id"] = json!(Uuid::new_v4().to_string());
        receipt["project_id"] = json!("project");
        receipt["session_id"] = json!("session");
        receipt["status"] = json!("confirmed");
        receipt["write_supported"] = json!(false);
        check_receipt(&receipt, "project", "session", &item)?;
        for key in receipt.as_object().unwrap().keys() {
            let mut bad = receipt.clone();
            bad[key] = Value::Null;
            assert!(
                check_receipt(&bad, "project", "session", &item).is_err(),
                "{key}"
            );
        }
        receipt["confirmation_id"] = receipt["submission_id"].clone();
        assert!(check_receipt(&receipt, "project", "session", &item).is_err());
        Ok(())
    }
}
