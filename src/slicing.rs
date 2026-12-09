use crate::store::{Error, Result, Store};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    fs::{self, File},
    os::unix::fs::DirBuilderExt,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::Arc,
};
use tokio::sync::{OwnedSemaphorePermit, Semaphore};
use uuid::Uuid;

const MAX_FILE: u64 = 24 * 1024 * 1024;
const MAX_ARCHIVE: u64 = 64 * 1024 * 1024;
const LOG: &str = "slice.log";

#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
pub(crate) struct Approval {
    pub(crate) id: String,
    pub(crate) preview_id: String,
    pub(crate) manifest_sha256: String,
    pub(crate) model_stl_sha256: String,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Plate {
    center_mm: [f64; 2],
    #[serde(default)]
    orientation: Orientation,
}

#[derive(Clone, Copy, Debug, Default, Deserialize, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Orientation {
    #[default]
    Upright,
    FlippedX,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SlicePlan {
    plates: Vec<Plate>,
    enable_support: bool,
}

impl SlicePlan {
    fn validate(&self) -> Result<()> {
        if !(1..=2).contains(&self.plates.len())
            || self.plates.iter().any(|plate| {
                let [x, y] = plate.center_mm;
                !(0.0..=330.0).contains(&x) || !(0.0..=320.0).contains(&y)
            })
        {
            return Err(Error::new(
                422,
                "bad_input",
                "Supply one or two plates with center_mm coordinates on the H2C bed",
            ));
        }
        Ok(())
    }
}

#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
struct SliceJob {
    slice_id: String,
    approval: Approval,
    plan: SlicePlan,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ConfirmationInput {
    receipt_sha256: String,
    sliced_3mf_sha256: String,
    plate_gcode_sha256: Vec<String>,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
pub(crate) struct ArtifactRecord {
    pub(crate) byte_length: usize,
    pub(crate) sha256: String,
}

#[derive(Deserialize, Serialize)]
struct Receipt {
    schema_version: u8,
    job: SliceJob,
    slicer_observations: Value,
    artifacts: BTreeMap<String, ArtifactRecord>,
}

impl Receipt {
    fn confirmation(&self, receipt_sha256: String) -> Result<ConfirmationInput> {
        let digest = |name: &str| {
            self.artifacts
                .get(name)
                .map(|item| item.sha256.clone())
                .ok_or_else(slice_mismatch)
        };
        Ok(ConfirmationInput {
            receipt_sha256,
            sliced_3mf_sha256: digest("sliced.3mf")?,
            plate_gcode_sha256: (1..=self.job.plan.plates.len())
                .map(|plate| digest(&format!("plate_{plate}.gcode")))
                .collect::<Result<_>>()?,
        })
    }
}

fn slice_mismatch() -> Error {
    Error::new(
        409,
        "slice_mismatch",
        "Confirmation or archive differs from this slice receipt",
    )
}

fn archive_error(error: Error) -> Error {
    if error.status == 404 {
        slice_mismatch()
    } else {
        error
    }
}

fn verified_receipt(conn: &Connection, job: &SliceJob) -> Result<(Receipt, String)> {
    let (raw, stored_digest) =
        get_artifact(conn, &job.slice_id, "receipt.json").map_err(archive_error)?;
    let expected: String = conn.query_row(
        "SELECT receipt_sha256 FROM slice_jobs WHERE id=?1",
        [&job.slice_id],
        |row| row.get(0),
    )?;
    if sha(&raw) != expected || stored_digest != expected {
        return Err(slice_mismatch());
    }
    let receipt: Receipt = serde_json::from_slice(&raw).map_err(|_| slice_mismatch())?;
    if receipt.schema_version != 1 || &receipt.job != job {
        return Err(slice_mismatch());
    }
    Ok((receipt, expected))
}

pub(crate) fn sha(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

fn missing() -> Error {
    Error::new(404, "not_found", "Resource not found")
}

fn approval(conn: &Connection, id: &str) -> Result<Approval> {
    conn.query_row(
        "SELECT preview_id,manifest_sha256,model_stl_sha256 FROM model_approvals WHERE id=?1",
        [id],
        |row| {
            Ok(Approval {
                id: id.to_owned(),
                preview_id: row.get(0)?,
                manifest_sha256: row.get(1)?,
                model_stl_sha256: row.get(2)?,
            })
        },
    )
    .optional()?
    .ok_or_else(missing)
}

fn slice_job(conn: &Connection, id: &str) -> Result<(SliceJob, String, Option<String>)> {
    let (approval_id, plan, state, failure) = conn
        .query_row(
            "SELECT approval_id,plan,state,failure FROM slice_jobs WHERE id=?1",
            [id],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get(2)?,
                    r.get(3)?,
                ))
            },
        )
        .optional()?
        .ok_or_else(missing)?;
    Ok((
        SliceJob {
            slice_id: id.to_owned(),
            approval: approval(conn, &approval_id)?,
            plan: serde_json::from_str(&plan)?,
        },
        state,
        failure,
    ))
}

fn confirmation_record(conn: &Connection, slice_id: &str) -> Result<Option<Value>> {
    Ok(conn.query_row(
        "SELECT id,receipt_sha256 FROM slice_confirmations WHERE slice_id=?1",
        [slice_id],
        |r| Ok(json!({"id":r.get::<_,String>(0)?,"slice_id":slice_id,"receipt_sha256":r.get::<_,String>(1)?})),
    ).optional()?)
}

fn get_artifact(conn: &Connection, id: &str, name: &str) -> Result<(Vec<u8>, String)> {
    conn.query_row(
        "SELECT content,sha256 FROM slice_artifacts WHERE slice_id=?1 AND name=?2",
        params![id, name],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )
    .optional()?
    .ok_or_else(missing)
}

pub(crate) fn read_slice_artifact(
    conn: &Connection,
    id: &str,
    name: &str,
) -> Result<(Vec<u8>, String, String)> {
    let (content, digest) = get_artifact(conn, id, name)?;
    if sha(&content) != digest {
        return Err(slice_mismatch());
    }
    let media_type = match name.rsplit_once('.').map(|(_, extension)| extension) {
        Some("3mf") => "model/3mf",
        Some("json") => "application/json",
        Some("xml") => "application/xml",
        Some("log" | "gcode") => "text/plain",
        _ => "application/octet-stream",
    };
    Ok((content, digest, media_type.to_owned()))
}

fn verify_artifacts(conn: &Connection, receipt: &Receipt) -> Result<()> {
    let id = &receipt.job.slice_id;
    for (name, recorded) in &receipt.artifacts {
        let inconsistent = || {
            Error::new(
                409,
                "slice_mismatch",
                format!("Archived {name} is missing or differs from its slice receipt"),
            )
        };
        let (content, digest) = get_artifact(conn, id, name).map_err(|error| {
            if error.status == 404 {
                inconsistent()
            } else {
                error
            }
        })?;
        if content.len() != recorded.byte_length
            || digest != recorded.sha256
            || sha(&content) != digest
        {
            return Err(inconsistent());
        }
    }
    let total: usize = conn.query_row(
        "SELECT count(*) FROM slice_artifacts WHERE slice_id=?1",
        [id],
        |row| row.get(0),
    )?;
    if total != receipt.artifacts.len() + 1 {
        return Err(slice_mismatch());
    }
    Ok(())
}

pub(crate) struct ApprovedPreview {
    pub(crate) session_id: String,
    pub(crate) model_uid: String,
    pub(crate) cad_identity: Value,
    pub(crate) manifest: Value,
}

fn approved_preview_unavailable(message: impl Into<String>) -> Error {
    Error::new(409, "approved_preview_unavailable", message)
}

pub(crate) fn verified_approved_preview(
    conn: &Connection,
    approval: &Approval,
) -> Result<ApprovedPreview> {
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
    .ok_or_else(|| approved_preview_unavailable("Approved CAD preview or its manifest is missing"))?;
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
        return Err(approved_preview_unavailable(
            "Approved CAD manifest differs from its original digest",
        ));
    }
    if approval.model_stl_sha256 != stl_digest || sha(&stl) != stl_digest {
        return Err(approved_preview_unavailable(
            "Approved CAD STL differs from its original digest",
        ));
    }
    let cad_identity = serde_json::from_str(&identity)
        .map_err(|_| approved_preview_unavailable("Approved CAD identity cannot be read"))?;
    let manifest: Value = serde_json::from_slice(&manifest)
        .map_err(|_| approved_preview_unavailable("Approved CAD manifest cannot be read"))?;
    if manifest["identity"] != cad_identity {
        return Err(approved_preview_unavailable(
            "Approved CAD identity differs from its manifest",
        ));
    }
    Ok(ApprovedPreview {
        session_id,
        model_uid,
        cad_identity,
        manifest,
    })
}

pub(crate) struct ConfirmedArchive {
    pub(crate) approval: Approval,
    pub(crate) artifacts: BTreeMap<String, ArtifactRecord>,
}

pub(crate) fn confirmed_archive(
    conn: &Connection,
    slice_id: &str,
    confirmation_id: &str,
    receipt_sha256: &str,
) -> Result<ConfirmedArchive> {
    let (job, state, _) = slice_job(conn, slice_id)?;
    let confirmation = confirmation_record(conn, slice_id)?
        .filter(|_| state == "ready")
        .ok_or_else(|| {
            Error::new(
                409,
                "queue_slice_unconfirmed",
                "Slice has no explicit result confirmation",
            )
        })?;
    if confirmation["id"] != confirmation_id || confirmation["receipt_sha256"] != receipt_sha256 {
        return Err(Error::new(
            409,
            "queue_confirmation_mismatch",
            "Confirmation ID and receipt SHA-256 must identify this exact slice",
        ));
    }
    let (mut receipt, digest) = verified_receipt(conn, &job)?;
    if digest != receipt_sha256 {
        return Err(slice_mismatch());
    }
    verify_artifacts(conn, &receipt)?;
    let length = conn.query_row(
        "SELECT length(content) FROM slice_artifacts WHERE slice_id=?1 AND name='receipt.json'",
        [slice_id],
        |row| row.get(0),
    )?;
    receipt.artifacts.insert(
        "receipt.json".to_owned(),
        ArtifactRecord {
            byte_length: length,
            sha256: digest,
        },
    );
    Ok(ConfirmedArchive {
        approval: job.approval,
        artifacts: receipt.artifacts,
    })
}

impl Store {
    pub(crate) fn approve_model(&self, preview_id: &str, manifest: &str) -> Result<Value> {
        let preview = self.preview(preview_id)?;
        if preview["snapshot"]["manifest_sha256"].as_str() != Some(manifest) {
            return Err(Error::new(
                409,
                "preview_mismatch",
                "Approval requires the selected bound preview and its manifest SHA-256",
            ));
        }
        let stl = preview["artifact"]["sha256"].as_str().unwrap();
        let conn = self.connection()?;
        conn.execute(
            "INSERT INTO model_approvals(id,preview_id,manifest_sha256,model_stl_sha256) VALUES (?1,?2,?3,?4) ON CONFLICT(preview_id) DO NOTHING",
            params![Uuid::new_v4().to_string(),preview_id,manifest,stl],
        )?;
        let id: String = conn.query_row(
            "SELECT id FROM model_approvals WHERE preview_id=?1",
            [preview_id],
            |r| r.get(0),
        )?;
        Ok(serde_json::to_value(approval(&conn, &id)?)?)
    }

    fn create_slice(&self, approval_id: &str, plan: SlicePlan) -> Result<SliceJob> {
        let conn = self.connection()?;
        let job = SliceJob {
            slice_id: Uuid::new_v4().to_string(),
            approval: approval(&conn, approval_id)?,
            plan,
        };
        conn.execute(
            "INSERT INTO slice_jobs(id,approval_id,plan) VALUES (?1,?2,?3)",
            params![job.slice_id, approval_id, serde_json::to_string(&job.plan)?],
        )?;
        Ok(job)
    }

    pub(crate) fn get_slice(&self, id: &str) -> Result<Value> {
        let conn = self.connection()?;
        let (job, state, failure) = slice_job(&conn, id)?;
        let mut record = json!({"job":job,"state":state});
        let artifact_url = |name: &str| format!("/v1/slices/{id}/artifacts/{name}");
        if state == "ready" {
            let (receipt, digest) = verified_receipt(&conn, &job)?;
            record["receipt"] =
                json!({"download_url":artifact_url("receipt.json"),"sha256":digest});
            record["result"] = serde_json::to_value(&receipt)?;
            record["confirm_with"] = serde_json::to_value(receipt.confirmation(digest)?)?;
            record["confirmation"] = json!(confirmation_record(&conn, id)?);
        }
        if let Some(failure) = failure {
            let log = conn
                .query_row(
                    "SELECT 1 FROM slice_artifacts WHERE slice_id=?1 AND name=?2",
                    params![id, LOG],
                    |_| Ok(()),
                )
                .optional()?;
            record["failure"] = json!({"code":failure,"log_url":log.map(|()|artifact_url(LOG))});
        }
        Ok(record)
    }

    pub(crate) fn slice_artifact(&self, id: &str, name: &str) -> Result<(Vec<u8>, String, String)> {
        read_slice_artifact(&*self.connection()?, id, name)
    }

    fn finish_slice(
        &self,
        id: &str,
        ready: bool,
        artifacts: BTreeMap<String, Vec<u8>>,
    ) -> Result<()> {
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        for (name, content) in &artifacts {
            tx.execute(
                "INSERT INTO slice_artifacts(slice_id,name,content,sha256) VALUES (?1,?2,?3,?4)",
                params![id, name, content, sha(content)],
            )?;
        }
        if ready {
            let receipt_digest = sha(&artifacts["receipt.json"]);
            tx.execute(
                "UPDATE slice_jobs SET state='ready',receipt_sha256=?2 WHERE id=?1 AND state='running'",
                params![id, receipt_digest],
            )?;
        } else {
            tx.execute(
                "UPDATE slice_jobs SET state='failed',failure='slice_worker_failed' WHERE id=?1 AND state='running'",
                [id],
            )?;
        }
        tx.commit()?;
        Ok(())
    }

    pub(crate) fn confirm_slice(&self, id: &str, input: ConfirmationInput) -> Result<Value> {
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let (job, state, _) = slice_job(&tx, id)?;
        if state != "ready" {
            return Err(Error::new(
                409,
                "slice_not_ready",
                "Only an archived ready slice can be confirmed",
            ));
        }
        let (receipt, expected_hash) = verified_receipt(&tx, &job)?;
        if input != receipt.confirmation(expected_hash.clone())? {
            return Err(slice_mismatch());
        }
        verify_artifacts(&tx, &receipt)?;
        tx.execute(
            "INSERT INTO slice_confirmations(id,slice_id,receipt_sha256) VALUES (?1,?2,?3) ON CONFLICT(slice_id) DO NOTHING",
            params![Uuid::new_v4().to_string(),id,expected_hash],
        )?;
        let result = confirmation_record(&tx, id)?.ok_or_else(slice_mismatch)?;
        tx.commit()?;
        Ok(result)
    }
}

pub struct Slicer {
    studio: PathBuf,
    profiles: PathBuf,
    _writer_lock: File,
    slot: Arc<Semaphore>,
}

struct WorkDir(PathBuf);

impl Drop for WorkDir {
    fn drop(&mut self) {
        if let Err(error) = fs::remove_dir_all(&self.0) {
            eprintln!("Could not clean slice working directory: {error}");
        }
    }
}

impl Slicer {
    pub fn open(store: &Store, studio: PathBuf, profiles: PathBuf) -> Result<Self> {
        let studio = studio.canonicalize()?;
        let profiles = profiles.canonicalize()?;
        if !studio.is_file() || !profiles.is_dir() {
            return Err(Error::new(
                422,
                "bad_input",
                "Configure a Bambu Studio executable and BBL profiles directory",
            ));
        }
        let lock = File::options()
            .create(true)
            .truncate(false)
            .write(true)
            .open(store.root().join("slice-writer.lock"))?;
        lock.try_lock().map_err(|_| {
            Error::new(
                409,
                "slice_writer_busy",
                "This data directory already has a slice writer",
            )
        })?;
        store.connection()?.execute(
            "UPDATE slice_jobs SET state='failed',failure='slice_interrupted' WHERE state='running'",
            [],
        )?;
        Ok(Self {
            studio,
            profiles,
            _writer_lock: lock,
            slot: Arc::new(Semaphore::new(1)),
        })
    }

    pub(crate) async fn start(
        self: Arc<Self>,
        store: Arc<Store>,
        approval_id: String,
        plan: SlicePlan,
    ) -> Result<Value> {
        plan.validate()?;
        let permit = self
            .slot
            .clone()
            .try_acquire_owned()
            .map_err(|_| Error::new(503, "slice_busy", "The local slice worker is busy"))?;
        // Creating the running row and spawning its worker share the same
        // detached task, including when the client hangs up during POST.
        tokio::task::spawn_blocking(move || {
            let job = store.create_slice(&approval_id, plan)?;
            let accepted = json!({"job":job,"state":"running"});
            tokio::task::spawn_blocking(move || self.execute_job(&store, job, permit));
            Ok(accepted)
        })
        .await
        .map_err(|error| Error::internal(error.to_string()))?
    }

    fn execute_job(&self, store: &Store, job: SliceJob, _permit: OwnedSemaphorePermit) {
        let mut files = BTreeMap::new();
        let outcome = self.capture(store, &job, &mut files);
        let ready = outcome.is_ok();
        if let Err(error) = outcome {
            eprintln!("Slice {} failed: {error}", job.slice_id);
            files.retain(|name, _| name == LOG);
        }
        if let Err(error) = store.finish_slice(&job.slice_id, ready, files) {
            eprintln!("Could not settle slice {}: {}", job.slice_id, error.message);
            if ready {
                let _ = store.finish_slice(&job.slice_id, false, BTreeMap::new());
            }
        }
    }

    fn capture(
        &self,
        store: &Store,
        job: &SliceJob,
        files: &mut BTreeMap<String, Vec<u8>>,
    ) -> std::result::Result<(), Box<dyn std::error::Error>> {
        let path = store.root().join(format!("slice-work-{}", job.slice_id));
        fs::DirBuilder::new().mode(0o700).create(&path)?;
        let dir = WorkDir(path);
        let (stl, digest) = store
            .model(&job.approval.preview_id)
            .map_err(|e| e.message)?;
        let (manifest, manifest_digest, _) = store
            .artifact(&job.approval.preview_id, "manifest.json")
            .map_err(|e| e.message)?;
        if digest != job.approval.model_stl_sha256
            || sha(&stl) != digest
            || manifest_digest != job.approval.manifest_sha256
            || sha(&manifest) != manifest_digest
        {
            return Err("Frozen preview failed its SHA-256 check".into());
        }
        let frozen_job = serde_json::to_vec(job)?;
        fs::write(dir.0.join("job.json"), &frozen_job)?;
        fs::write(dir.0.join("model.stl"), &stl)?;
        let log_path = dir.0.join(LOG);
        let log = File::create_new(&log_path)?;
        let status = Command::new("python3")
            .args(["-I", "-c", include_str!("../slicer/bambu_job.py")])
            .arg(&self.studio)
            .arg(&self.profiles)
            .current_dir(&dir.0)
            .stdin(Stdio::null())
            .stdout(log.try_clone()?)
            .stderr(log)
            .status();
        files.insert(LOG.to_owned(), read_file(&log_path)?);
        if !status?.success() {
            return Err("Local Bambu Studio adapter failed; see archived slice.log".into());
        }
        for (name, expected) in [("job.json", frozen_job), ("model.stl", stl)] {
            if read_file(&dir.0.join(name))? != expected {
                return Err("Private slice input changed during the job".into());
            }
        }
        let mut names = [
            "job.json",
            "preset-sources.json",
            "machine.json",
            "process.json",
            "filament.json",
            "input.3mf",
            "sliced.3mf",
            "effective-config.json",
            "model-settings.xml",
            "slice-info.xml",
            "result.json",
        ]
        .map(str::to_owned)
        .to_vec();
        for n in 1..=job.plan.plates.len() {
            names.extend([
                format!("plate_{n}.gcode"),
                format!("plate_{n}.json"),
                format!("plate_{n}-input.json"),
            ]);
        }
        let mut size = files[LOG].len() as u64;
        for name in names {
            let content = read_file(&dir.0.join(&name))?;
            size += content.len() as u64;
            if size > MAX_ARCHIVE {
                return Err("Slice archive exceeds its byte limit".into());
            }
            files.insert(name, content);
        }
        let observations = serde_json::from_slice(&read_file(&dir.0.join("observations.json"))?)?;
        let receipt = Receipt {
            schema_version: 1,
            job: job.clone(),
            slicer_observations: observations,
            artifacts: files
                .iter()
                .map(|(name, content)| {
                    (
                        name.clone(),
                        ArtifactRecord {
                            byte_length: content.len(),
                            sha256: sha(content),
                        },
                    )
                })
                .collect(),
        };
        files.insert("receipt.json".to_owned(), serde_json::to_vec(&receipt)?);
        Ok(())
    }
}

fn read_file(path: &Path) -> std::io::Result<Vec<u8>> {
    let meta = path.symlink_metadata()?;
    if !meta.is_file() || meta.len() > MAX_FILE {
        return Err(std::io::Error::other("Invalid slice artifact type or size"));
    }
    fs::read(path)
}
