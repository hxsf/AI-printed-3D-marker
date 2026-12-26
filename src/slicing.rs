use crate::store::{Error, Result, Store};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    fs::{self, File},
    io::{Read, Write},
    os::unix::{fs::DirBuilderExt, net::UnixStream},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::Arc,
    time::Duration,
};
use tokio::sync::{Mutex, OwnedSemaphorePermit, Semaphore};
use uuid::Uuid;

mod parts;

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
    #[serde(
        default,
        skip_serializing_if = "Option::is_none",
        deserialize_with = "part_field"
    )]
    part_id: Option<String>,
    #[serde(
        default,
        skip_serializing_if = "Option::is_none",
        deserialize_with = "part_field"
    )]
    part_stl_sha256: Option<String>,
}

// Omission explicitly selects the entire frozen model. Null cannot silently
// turn a failed part lookup into a whole-model request.
fn part_field<'de, D: serde::Deserializer<'de>>(
    d: D,
) -> std::result::Result<Option<String>, D::Error> {
    String::deserialize(d).map(Some)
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

// The Worker supports one recipe. These are assertions about that recipe,
// never filenames or settings to forward to the slicer.
#[derive(Deserialize, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct SlicePresets {
    machine: String,
    filament: String,
    process: String,
    bed: String,
}

impl Default for SlicePresets {
    fn default() -> Self {
        Self {
            machine: "Bambu Lab H2C 0.4 nozzle".into(),
            filament: "Bambu PETG Basic @BBL H2C 0.4 nozzle".into(),
            process: "0.20mm Standard @BBL H2C".into(),
            bed: "Textured PEI Plate".into(),
        }
    }
}

impl SlicePresets {
    fn matches(&self, config: &Value, support: bool) -> bool {
        config["printer_settings_id"] == self.machine
            && config["filament_settings_id"] == json!([self.filament])
            && config["print_settings_id"] == self.process
            && config["curr_bed_type"] == self.bed
            && config["enable_support"] == if support { "1" } else { "0" }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SliceRequest {
    // Only omission opts into the legacy unkeyed contract. In particular a
    // malformed or null key must never silently allocate another job.
    #[serde(default, deserialize_with = "submission_id")]
    submission_id: Option<String>,
    #[serde(default)]
    presets: SlicePresets,
    plates: Vec<Plate>,
    enable_support: bool,
}

fn submission_id<'de, D: serde::Deserializer<'de>>(
    input: D,
) -> std::result::Result<Option<String>, D::Error> {
    let id = String::deserialize(input)?;
    if !Uuid::parse_str(&id).is_ok_and(|uuid| uuid.to_string() == id) {
        return Err(serde::de::Error::custom(
            "submission_id must be a canonical UUID",
        ));
    }
    Ok(Some(id))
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

impl SliceJob {
    // This is the original admission receipt. GET /slices/{id} owns live state.
    fn accepted(&self, id: Option<&str>, presets: &SlicePresets) -> Value {
        let mut result = json!({"job":self,"state":"running"});
        if let Some(id) = id {
            result["submission_id"] = json!(id);
            result["presets"] = json!(presets);
        }
        result
    }
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ConfirmationInput {
    receipt_sha256: String,
    sliced_3mf_sha256: String,
    plate_gcode_sha256: Vec<String>,
}

#[derive(Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(crate) struct SlicePage {
    after: Option<String>,
    limit: usize,
}

impl Default for SlicePage {
    fn default() -> Self {
        Self {
            after: None,
            limit: 100,
        }
    }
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
    parts::verify_archive(conn, &receipt)?;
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

fn session_slices(conn: &Connection, sid: &str, page: SlicePage) -> Result<Value> {
    if !(1..=1000).contains(&page.limit) {
        return Err(Error::new(
            422,
            "bad_input",
            "Slice limit must be 1 to 1000",
        ));
    }
    let after = page
        .after
        .as_deref()
        .map(|id| {
            Uuid::parse_str(id)
                .map(|id| id.to_string())
                .map_err(|_| Error::new(422, "bad_input", "Slice cursor must be a UUID"))
        })
        .transpose()?;
    let exists: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM sessions WHERE id=?1)",
        [sid],
        |row| row.get(0),
    )?;
    if !exists {
        return Err(missing());
    }
    // This is discovery metadata, not an archive-integrity or approval result.
    // Detail/artifact reads keep their existing receipt and byte verification.
    // UUID ordering is not chronology. Refresh from the first page, since a
    // running job with an earlier UUID may settle after the previous scan.
    let mut statement = conn.prepare(
        "SELECT j.id,p.id FROM slice_jobs j
         JOIN model_approvals a ON a.id=j.approval_id
         JOIN previews p ON p.id=a.preview_id
         WHERE p.session_id=?1 AND j.state='ready' AND (?2 IS NULL OR j.id>?2)
         ORDER BY j.id ASC LIMIT ?3",
    )?;
    let mut records = statement
        .query_map(params![sid, after, page.limit + 1], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let has_more = records.len() > page.limit;
    records.truncate(page.limit);
    let next_after = records
        .last()
        .filter(|_| has_more)
        .map(|record| record.0.clone());
    let items = records.into_iter().map(|(slice_id, preview_id)| {
        json!({"slice_id":slice_id,"preview_id":preview_id,"session_id":sid})
    }).collect::<Vec<_>>();
    Ok(json!({"items":items,"next_after":next_after}))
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

#[derive(Default)]
struct FeedbackProjection {
    redactions: u64,
    truncations: u64,
}

impl FeedbackProjection {
    fn text(&mut self, value: &Value, limit: usize) -> Value {
        let Some(text) = value.as_str() else {
            return Value::Null;
        };
        let (text, stats) = crate::feedback_content::clean_text(text, limit);
        self.redactions += stats["redactions"].as_u64().unwrap_or(0);
        self.truncations += stats["truncations"].as_u64().unwrap_or(0);
        json!(text)
    }

    fn setting(&mut self, value: &Value) -> Value {
        match value {
            Value::String(_) => self.text(value, 256),
            Value::Bool(_) | Value::Number(_) => value.clone(),
            Value::Array(values)
                if values.len() <= 16
                    && values
                        .iter()
                        .all(|v| v.is_string() || v.is_number() || v.is_boolean()) =>
            {
                json!(values.iter().map(|v| self.setting(v)).collect::<Vec<_>>())
            }
            _ => Value::Null,
        }
    }

    fn metric(&mut self, value: &Value) -> Value {
        let valid = value["status"] == "reported"
            && value["value"]
                .as_f64()
                .is_some_and(|v| v.is_finite() && v >= 0.0);
        json!({"value":if valid {value["value"].clone()} else {Value::Null},
            "status":if valid {"reported"} else {"unavailable"},"source":self.text(&value["source"],512)})
    }
}

fn feedback_vector(value: &Value, length: usize) -> Value {
    if value.as_array().is_some_and(|values| {
        values.len() == length
            && values
                .iter()
                .all(|v| v.as_f64().is_some_and(f64::is_finite))
    }) {
        value.clone()
    } else {
        Value::Null
    }
}

/// Read a specifically selected archived slice plate. This is an existing slice
/// job, independent of CAD attempts/events; it does not slice, confirm or enqueue.
pub(crate) fn feedback_plate(
    conn: &Connection,
    sid: &str,
    preview_id: &str,
    slice_id: &str,
    plate_number: u32,
) -> Result<Value> {
    if [sid, preview_id, slice_id]
        .iter()
        .any(|id| Uuid::parse_str(id).is_err())
    {
        return Err(Error::invalid("Feedback slice references must be UUIDs"));
    }
    let owned: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM previews WHERE id=?1 AND session_id=?2)",
        params![preview_id, sid],
        |r| r.get(0),
    )?;
    if !owned {
        return Err(Error::reference(
            "Feedback slice preview must belong to this session",
        ));
    }
    let (job, state, _) = slice_job(conn, slice_id)?;
    if job.approval.preview_id != preview_id {
        return Err(Error::reference(
            "Feedback slice must belong to the selected approved preview",
        ));
    }
    if state != "ready" {
        return Err(Error::new(
            409,
            "slice_not_ready",
            "Plate feedback requires an archived ready slice",
        ));
    }
    job.plan.validate().map_err(|_| slice_mismatch())?;
    if plate_number == 0 || plate_number as usize > job.plan.plates.len() {
        return Err(Error::reference(
            "Selected plate is absent from this slice plan",
        ));
    }
    let approved = verified_approved_preview(conn, &job.approval)?;
    if approved.session_id != sid {
        return Err(Error::reference(
            "Approved slice belongs to another session",
        ));
    }
    let (receipt, receipt_sha256) = verified_receipt(conn, &job)?;
    verify_artifacts(conn, &receipt)?;
    let confirmation = confirmation_record(conn, slice_id)?;
    if confirmation
        .as_ref()
        .is_some_and(|value| value["receipt_sha256"] != receipt_sha256)
    {
        return Err(slice_mismatch());
    }
    let observations = &receipt.slicer_observations;
    let plates = observations["plates"]
        .as_array()
        .ok_or_else(slice_mismatch)?;
    // The existing adapter assigns one unique observation and G-code to every
    // planned plate. No geometry is recomputed or inferred from current state.
    if plates.len() != job.plan.plates.len()
        || (1..=plates.len())
            .any(|number| plates.iter().filter(|p| p["plate"] == number).count() != 1)
    {
        return Err(slice_mismatch());
    }
    let plate = plates
        .iter()
        .find(|p| p["plate"] == plate_number)
        .ok_or_else(slice_mismatch)?;
    let gcode_name = format!("plate_{plate_number}.gcode");
    let input_name = format!("plate_{plate_number}-input.json");
    let placement_name = format!("plate_{plate_number}.json");
    if plate["gcode_artifact"] != gcode_name
        || plate["input_artifact"] != input_name
        || plate["placement_artifact"] != placement_name
    {
        return Err(slice_mismatch());
    }
    let descriptor = |name: &str| -> Result<Value> {
        let record = receipt.artifacts.get(name).ok_or_else(slice_mismatch)?;
        Ok(json!({"name":name,"sha256":record.sha256,"byte_length":record.byte_length}))
    };
    let read_json = |name: &str| -> Result<Value> {
        descriptor(name)?;
        serde_json::from_slice(&get_artifact(conn, slice_id, name)?.0).map_err(|_| slice_mismatch())
    };
    let input = read_json(&input_name)?;
    let planned = &job.plan.plates[plate_number as usize - 1];
    if input["slice_id"] != slice_id
        || input["approval"] != serde_json::to_value(&job.approval)?
        || input["placement"]["plate"] != plate_number
        || input["placement"]["center_mm"] != json!(planned.center_mm)
        || input["placement"]["orientation"] != json!(planned.orientation)
    {
        return Err(slice_mismatch());
    }
    for name in [
        "machine.json",
        "process.json",
        "filament.json",
        "input.3mf",
        "preset-sources.json",
    ] {
        if input["input_sha256"][name] != descriptor(name)?["sha256"] {
            return Err(slice_mismatch());
        }
    }
    let effective = read_json("effective-config.json")?;
    let preset_sources = read_json("preset-sources.json")?;
    let mut projection = FeedbackProjection::default();
    let mut effective_config = json!({});
    for key in [
        "printer_settings_id",
        "print_settings_id",
        "filament_settings_id",
        "filament_type",
        "nozzle_diameter",
        "layer_height",
        "curr_bed_type",
        "enable_support",
        "support_type",
        "support_threshold_angle",
        "support_remove_small_overhang",
        "support_on_build_plate_only",
        "support_top_z_distance",
        "support_bottom_z_distance",
        "support_object_xy_distance",
        "version",
    ] {
        effective_config[key] = projection.setting(&effective[key]);
    }
    let mut presets = json!({"source":"archived preset-sources.json","resolved_presets":{}});
    for key in ["machine", "process", "filament"] {
        presets["resolved_presets"][key] =
            projection.text(&preset_sources["resolved_presets"][key], 256);
    }
    // Source paths and preset bodies are not feedback content. Preserve only
    // already-recorded SHA-256 values; missing legacy provenance stays unavailable.
    if let Some(sources) = preset_sources["source_file_sha256"].as_object() {
        let hashes = sources
            .values()
            .map(|v| {
                v.as_str()
                    .filter(|v| {
                        v.len() == 64
                            && v.bytes()
                                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
                    })
                    .ok_or_else(slice_mismatch)
            })
            .collect::<Result<Vec<_>>>()?;
        presets["source_file_count"] = json!(hashes.len());
        presets["source_sha256"] = if hashes.len() <= 128 {
            json!(hashes)
        } else {
            Value::Null
        };
        presets["source_digests_omitted"] = json!(hashes.len() > 128);
    } else {
        presets["source_file_count"] = Value::Null;
        presets["source_sha256"] = Value::Null;
    }
    let mut selected = json!({"plate":plate_number,"center_mm":planned.center_mm,"orientation":planned.orientation});
    if let Some(part) = &planned.part_id {
        selected["part_id"] = json!(part);
        selected["part_stl_sha256"] = json!(planned.part_stl_sha256);
    }
    for (key, length) in [
        ("bbox_mm", 4),
        ("observed_bbox_mm", 4),
        ("observed_model_bbox_mm", 4),
        ("transform", 12),
        ("observed_build_transform", 12),
    ] {
        selected[key] = feedback_vector(&plate[key], length);
    }
    selected["object_name"] = projection.text(&plate["object_name"], 256);
    selected["triangle_count"] = json!(plate["triangle_count"].as_u64());
    selected["height_mm"] = plate["height_mm"]
        .as_f64()
        .filter(|v| v.is_finite() && *v >= 0.0)
        .map_or(Value::Null, |v| json!(v));
    for key in [
        "estimated_seconds",
        "total_filament_g",
        "support_filament_g",
    ] {
        selected[key] = projection.metric(&plate[key]);
    }
    selected["support_used"] = json!(plate["support_used"].as_bool());
    selected["support_location"] = json!("not_determined_by_plate_summary");
    selected["support_used_source"] = projection.text(&plate["support_used_source"], 512);
    selected["warning"] = projection.text(&plate["warning"], 2048);
    let slicer = json!({"name":projection.text(&observations["slicer"]["name"],256),
        "version":projection.text(&observations["slicer"]["version"],256),"source":"archived receipt.json"});
    let mut artifacts = json!({});
    for (key, name) in [
        ("gcode", gcode_name.as_str()),
        ("plate_input", input_name.as_str()),
        ("placement", placement_name.as_str()),
        ("input_project", "input.3mf"),
        ("sliced_project", "sliced.3mf"),
        ("effective_config", "effective-config.json"),
        ("preset_sources", "preset-sources.json"),
        ("machine_preset", "machine.json"),
        ("process_preset", "process.json"),
        ("filament_preset", "filament.json"),
    ] {
        artifacts[key] = descriptor(name)?;
    }
    artifacts["receipt"] = json!({"name":"receipt.json","sha256":receipt_sha256,"byte_length":get_artifact(conn,slice_id,"receipt.json")?.0.len()});
    let source_commit: Option<String> = conn
        .query_row(
            "SELECT commit_id FROM preview_source_commits WHERE preview_id=?1",
            [preview_id],
            |r| r.get(0),
        )
        .optional()?;
    if source_commit.as_ref().is_some_and(|v| {
        v.len() != 40
            || !v
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    }) {
        return Err(slice_mismatch());
    }
    Ok(
        json!({"schema":"feedback-slice-plate/v1","execution_kind":"slice_job","state":"ready",
        "session_id":sid,"preview_id":preview_id,"source_commit_id":source_commit,"slice_id":slice_id,"plate_number":plate_number,
        "approval":job.approval,"receipt_sha256":receipt_sha256,"confirmation":confirmation,
        "selected_plan":{"plate":plate_number,"center_mm":planned.center_mm,"orientation":planned.orientation,"enable_support":job.plan.enable_support},
        "selected_plate":selected,"slicer":slicer,"effective_config":effective_config,"effective_config_scope":"whole_slice_job","presets":presets,"artifacts":artifacts,
        "filtering":{"redactions":projection.redactions,"truncations":projection.truncations,
            "unknown_fields":"omitted","missing_optional_fields":"null or unavailable"},
        "included_binary_or_log_bytes":false,"measurements_are_slicer_estimates":true}),
    )
}

impl Store {
    pub(crate) fn list_session_slices(&self, sid: &str, page: SlicePage) -> Result<Value> {
        session_slices(&*self.connection()?, sid, page)
    }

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

    fn slice_submission(&self, id: &str) -> Result<Option<(SliceJob, SlicePresets)>> {
        let conn = self.connection()?;
        let saved = conn
            .query_row(
                "SELECT slice_id,presets FROM slice_submissions WHERE submission_id=?1",
                [id],
                |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)),
            )
            .optional()?;
        let Some((slice_id, presets)) = saved else {
            return Ok(None);
        };
        let (job, _, _) = slice_job(&conn, &slice_id)?;
        Ok(Some((job, serde_json::from_str(&presets)?)))
    }

    fn create_slice(
        &self,
        approval_id: &str,
        plan: SlicePlan,
        submission_id: Option<&str>,
        presets: &SlicePresets,
    ) -> Result<(SliceJob, Option<parts::PartMeshes>)> {
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let mut job = SliceJob {
            slice_id: Uuid::new_v4().to_string(),
            approval: approval(&tx, approval_id)?,
            plan,
        };
        let meshes = parts::PartMeshes::freeze(&tx, &mut job)?;
        tx.execute(
            "INSERT INTO slice_jobs(id,approval_id,plan) VALUES (?1,?2,?3)",
            params![job.slice_id, approval_id, serde_json::to_string(&job.plan)?],
        )?;
        if let Some(id) = submission_id {
            tx.execute(
                "INSERT INTO slice_submissions(submission_id,slice_id,presets) VALUES (?1,?2,?3)",
                params![id, job.slice_id, serde_json::to_string(presets)?],
            )?;
        }
        tx.commit()?;
        Ok((job, meshes))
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

enum Runtime {
    Local(PathBuf, PathBuf),
    Worker(PathBuf),
}

pub struct Slicer {
    runtime: Runtime,
    _writer_lock: File,
    admission: Arc<Mutex<()>>,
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
    // Connecting to the slice socket would reserve the Worker.
    pub(crate) fn configured_mode(&self) -> &'static str {
        match &self.runtime {
            Runtime::Local(..) => "local",
            Runtime::Worker(_) => "worker",
        }
    }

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
        Self::with_runtime(store, Runtime::Local(studio, profiles))
    }

    pub fn worker(store: &Store, scratch: PathBuf) -> Result<Self> {
        Self::with_runtime(store, Runtime::Worker(scratch.canonicalize()?))
    }

    fn with_runtime(store: &Store, runtime: Runtime) -> Result<Self> {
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
            runtime,
            _writer_lock: lock,
            admission: Arc::new(Mutex::new(())),
            slot: Arc::new(Semaphore::new(1)),
        })
    }

    pub(crate) async fn start(
        slicer: Option<Arc<Self>>,
        store: Arc<Store>,
        approval_id: String,
        input: SliceRequest,
    ) -> Result<Value> {
        let plan = SlicePlan {
            plates: input.plates,
            enable_support: input.enable_support,
        };
        plan.validate_selection()?;
        let id = input.submission_id;
        let presets = input.presets;
        let mut admission = None;
        if let Some(key) = &id {
            // Existing receipts need neither the Worker nor the admission lock.
            // A concurrent first submit may commit while we wait for that lock.
            let lookup = || {
                let key = key.clone();
                crate::api::run(store.clone(), move |s| s.slice_submission(&key))
            };
            let mut prior = lookup().await?;
            if prior.is_none()
                && let Some(slicer) = &slicer
            {
                admission = Some(slicer.admission.clone().lock_owned().await);
                prior = lookup().await?;
            }
            if let Some((job, saved)) = prior {
                if job.approval.id != approval_id
                    || !job.plan.matches_submission(&plan)
                    || saved != presets
                {
                    return Err(Error::new(
                        409,
                        "slice_submission_conflict",
                        "This submission_id already belongs to a different slice request",
                    ));
                }
                return Ok(job.accepted(Some(key), &saved));
            }
        }
        if presets != SlicePresets::default() {
            return Err(Error::invalid(
                "Only the fixed H2C slice presets are supported",
            ));
        }
        let slicer = slicer.ok_or_else(|| {
            Error::new(
                503,
                "slicer_disabled",
                "Bambu Studio slicing is not configured",
            )
        })?;
        plan.validate()?;
        let permit = slicer
            .slot
            .clone()
            .try_acquire_owned()
            .map_err(|_| Error::new(503, "slice_busy", "The local slice worker is busy"))?;
        // No running row until the Worker has accepted a reservation. Never retry a lost dispatch.
        let lane = if let Runtime::Worker(root) = &slicer.runtime {
            let reserve = async {
                use tokio::io::AsyncReadExt;
                let mut socket = tokio::net::UnixStream::connect(root.join("bambu.sock")).await?;
                let mut ready = [0; 4];
                socket.read_exact(&mut ready).await?;
                if &ready != b"H2C1" {
                    return Err(std::io::Error::other("Worker not ready"));
                }
                let socket = socket.into_std()?;
                socket.set_nonblocking(false)?;
                socket.set_write_timeout(Some(Duration::from_secs(4)))?;
                socket.set_read_timeout(Some(Duration::from_secs(190)))?;
                Ok(socket)
            };
            let unavailable = || {
                Error::new(
                    503,
                    "slicer_unavailable",
                    "切片 Worker 忙或未就绪，请检查 Worker 日志、Bambu 02.09.02.62 只读挂载和 H2C 预设后重试",
                )
            };
            Some(
                tokio::time::timeout(Duration::from_secs(4), reserve)
                    .await
                    .map_err(|_| unavailable())?
                    .map_err(|_| unavailable())?,
            )
        } else {
            None
        };
        // Creating the running row and spawning its worker share the same
        // detached task, including when the client hangs up during POST.
        tokio::task::spawn_blocking(move || {
            let _admission = admission;
            let (job, meshes) = store.create_slice(&approval_id, plan, id.as_deref(), &presets)?;
            let accepted = job.accepted(id.as_deref(), &presets);
            let expected = id.map(|_| presets);
            tokio::task::spawn_blocking(move || {
                slicer.execute_job(&store, job, permit, lane, expected, meshes)
            });
            Ok(accepted)
        })
        .await
        .map_err(|error| Error::internal(error.to_string()))?
    }

    fn execute_job(
        &self,
        store: &Store,
        job: SliceJob,
        _permit: OwnedSemaphorePermit,
        lane: Option<UnixStream>,
        presets: Option<SlicePresets>,
        meshes: Option<parts::PartMeshes>,
    ) {
        let mut files = BTreeMap::new();
        let outcome = self.capture(store, &job, &mut files, lane, presets, meshes.as_ref());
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
        lane: Option<UnixStream>,
        presets: Option<SlicePresets>,
        meshes: Option<&parts::PartMeshes>,
    ) -> std::result::Result<(), Box<dyn std::error::Error>> {
        let root = match &self.runtime {
            Runtime::Local(..) => store.root(),
            Runtime::Worker(path) => path.as_path(),
        };
        let path = root.join(format!("slice-work-{}", job.slice_id));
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
        let selected = meshes
            .map(|m| m.inputs(&job.plan))
            .transpose()
            .map_err(|e| e.message)?
            .unwrap_or_default();
        for (name, data) in &selected {
            fs::write(dir.0.join(name), data)?;
        }
        let log_path = dir.0.join(LOG);
        let success = match (&self.runtime, lane) {
            (Runtime::Worker(_), Some(mut socket)) => {
                socket.write_all(job.slice_id.as_bytes())?;
                let mut status = [0];
                socket.read_exact(&mut status)?;
                status == [1]
            }
            (Runtime::Local(studio, profiles), None) => {
                let log = File::create_new(&log_path)?;
                let status = Command::new("python3")
                    .args(["-I", "-c", include_str!("../slicer/bambu_job.py")])
                    .arg(studio)
                    .arg(profiles)
                    .current_dir(&dir.0)
                    .stdin(Stdio::null())
                    .stdout(log.try_clone()?)
                    .stderr(log)
                    .status();
                status?.success()
            }
            _ => return Err("Missing slice reservation".into()),
        };
        files.insert(LOG.to_owned(), read_file(&log_path)?);
        if !success {
            return Err("Local Bambu Studio adapter failed; see archived slice.log".into());
        }
        for (name, data) in &selected {
            if read_file(&dir.0.join(name))? != *data {
                return Err("Part STL changed during slicing".into());
            }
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
        // Fail closed if the Worker's installed recipe and the original
        // submission ever disagree, even if the adapter reports success.
        if let Some(presets) = presets {
            let config = serde_json::from_slice(&files["effective-config.json"])?;
            if !presets.matches(&config, job.plan.enable_support) {
                return Err("Effective configuration differs from the slice submission".into());
            }
        }
        let observations = serde_json::from_slice(&read_file(&dir.0.join("observations.json"))?)?;
        parts::verify_plates(job, &observations, meshes, |name| {
            serde_json::from_slice(files.get(name).ok_or_else(slice_mismatch)?)
                .map_err(|_| slice_mismatch())
        })
        .map_err(|e| e.message)?;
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

#[test]
fn submitted_presets_must_match_the_effective_config() {
    let presets = SlicePresets::default();
    let config = json!({
        "printer_settings_id": presets.machine,
        "filament_settings_id": [presets.filament],
        "print_settings_id": presets.process,
        "curr_bed_type": presets.bed,
        "enable_support": "0",
    });
    assert!(presets.matches(&config, false));
    assert!(!presets.matches(&config, true));
    for field in config.as_object().unwrap().keys() {
        let mut other = config.clone();
        other[field] = json!("different");
        assert!(!presets.matches(&other, false));
    }
}

#[cfg(test)]
mod feedback_tests {
    use super::*;
    const SID: &str = "11111111-1111-4111-8111-111111111111";
    const OTHER: &str = "22222222-2222-4222-8222-222222222222";
    const PID: &str = "33333333-3333-4333-8333-333333333333";
    const AID: &str = "44444444-4444-4444-8444-444444444444";
    const SLICE: &str = "55555555-5555-4555-8555-555555555555";
    const LATER: &str = "66666666-6666-4666-8666-666666666666";
    const APPROVAL: &str = "77777777-7777-4777-8777-777777777777";

    // Storage-only synthetic archives test bindings/projections; these bytes do
    // not claim to be newly sliced 3MF, executable G-code or a CAD result.
    fn fixture(state: &str, defect: &str, optional: bool) -> (Connection, SliceJob) {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(include_str!("schema.sql")).unwrap();
        for sid in [SID, OTHER] {
            conn.execute("INSERT INTO sessions(id,model_uid) VALUES (?1,?1)", [sid])
                .unwrap();
        }
        conn.execute("INSERT INTO attempts(id,session_id,input_revision,goal,workspace_path) VALUES (?1,?2,1,'private goal','/private')",params![AID,SID]).unwrap();
        let stl = b"synthetic original STL";
        let identity = json!({"model_uid":SID,"preview_id":PID,"part_id":"part-1","version":"v1","geometry_sha256":sha(b"synthetic BREP")});
        let manifest = serde_json::to_vec(&json!({"identity":identity})).unwrap();
        conn.execute("INSERT INTO previews(id,session_id,attempt_id,input_revision,source_python,parameters,geometry_refs,stl,sha256) VALUES (?1,?2,?3,1,'private source','{}','[]',?4,?5)",params![PID,SID,AID,if defect=="stl" {b"changed STL".as_slice()} else {stl.as_slice()},sha(stl)]).unwrap();
        conn.execute("INSERT INTO preview_snapshots(preview_id,cad_identity,manifest_sha256) VALUES (?1,?2,?3)",params![PID,identity.to_string(),sha(&manifest)]).unwrap();
        conn.execute("INSERT INTO snapshot_artifacts(preview_id,name,content,sha256,media_type) VALUES (?1,'manifest.json',?2,?3,'application/json')",params![PID,manifest,sha(&manifest)]).unwrap();
        conn.execute(
            "INSERT INTO preview_source_commits(preview_id,commit_id) VALUES (?1,?2)",
            params![PID, "a".repeat(40)],
        )
        .unwrap();
        let approval = Approval {
            id: APPROVAL.into(),
            preview_id: PID.into(),
            manifest_sha256: sha(&manifest),
            model_stl_sha256: sha(stl),
        };
        conn.execute("INSERT INTO model_approvals(id,preview_id,manifest_sha256,model_stl_sha256) VALUES (?1,?2,?3,?4)",params![approval.id,PID,approval.manifest_sha256,approval.model_stl_sha256]).unwrap();
        let plan = SlicePlan {
            plates: vec![
                Plate {
                    center_mm: [100.0, 110.0],
                    orientation: Orientation::Upright,
                    part_id: None,
                    part_stl_sha256: None,
                },
                Plate {
                    center_mm: [104.0, 130.0],
                    orientation: Orientation::FlippedX,
                    part_id: None,
                    part_stl_sha256: None,
                },
            ],
            enable_support: true,
        };
        let job = SliceJob {
            slice_id: SLICE.into(),
            approval,
            plan,
        };
        for id in [SLICE, LATER] {
            conn.execute(
                "INSERT INTO slice_jobs(id,approval_id,plan) VALUES (?1,?2,?3)",
                params![id, APPROVAL, serde_json::to_string(&job.plan).unwrap()],
            )
            .unwrap();
        }
        let mut files = BTreeMap::new();
        for name in ["machine.json", "process.json", "filament.json"] {
            files.insert(
                name.to_owned(),
                serde_json::to_vec(
                    &json!({"name":name,"machine_start_gcode":"PRIVATE CONFIG CODE"}),
                )
                .unwrap(),
            );
        }
        files.insert("job.json".into(), serde_json::to_vec(&job).unwrap());
        files.insert("input.3mf".into(), b"synthetic input project".to_vec());
        files.insert("sliced.3mf".into(), b"synthetic sliced project".to_vec());
        files.insert("slice.log".into(), b"PRIVATE RAW LOG".to_vec());
        files.insert("effective-config.json".into(),serde_json::to_vec(&if optional {json!({"printer_settings_id":"archived H2C","print_settings_id":"archived standard","filament_settings_id":["archived PETG"],"filament_type":["PETG"],"nozzle_diameter":["0.4","0.4"],"layer_height":"0.2","curr_bed_type":"Textured PEI Plate","enable_support":"1","version":"archived-config-1","machine_start_gcode":"PRIVATE CONFIG CODE","api_key":"PRIVATE KEY"})} else {json!({"unknown_optional":"PRIVATE OPTIONAL"})}).unwrap());
        files.insert("preset-sources.json".into(),serde_json::to_vec(&json!({"resolved_presets":{"machine":"archived machine","process":"archived process","filament":"archived filament"},"source_file_sha256":{"/PRIVATE/SOURCE/PATH":sha(b"synthetic preset")}})).unwrap());
        let input_hashes: Value = json!(
            [
                "machine.json",
                "process.json",
                "filament.json",
                "input.3mf",
                "preset-sources.json"
            ]
            .iter()
            .map(|name| (name.to_string(), json!(sha(&files[*name]))))
            .collect::<serde_json::Map<_, _>>()
        );
        let mut plates = Vec::new();
        for (index, planned) in job.plan.plates.iter().enumerate() {
            let number = index + 1;
            let placement = json!({"plate":number,"center_mm":planned.center_mm,"orientation":planned.orientation,"object_name":format!("synthetic-plate-{number}")});
            let mut input = json!({"slice_id":SLICE,"approval":job.approval,"input_sha256":input_hashes,"placement":placement});
            if defect == "input" && number == 2 {
                input["slice_id"] = json!(LATER);
            }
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
                format!("PRIVATE SYNTHETIC GCODE {number}").into_bytes(),
            );
            let mut observation = placement;
            observation["gcode_artifact"] = json!(format!("plate_{number}.gcode"));
            observation["input_artifact"] = json!(format!("plate_{number}-input.json"));
            observation["placement_artifact"] = json!(format!("plate_{number}.json"));
            if defect == "plate" && number == 2 {
                observation["gcode_artifact"] = json!("plate_1.gcode");
            }
            if optional {
                observation["estimated_seconds"] =
                    json!({"value":100*number,"status":"reported","source":"archived result.json"});
                observation["support_used"] = json!(true);
                observation["warning"] = json!("Authorization: Bearer SYNTHETIC CREDENTIAL");
                observation["raw_tool"] = json!("PRIVATE TOOL");
            }
            plates.push(observation);
        }
        let receipt = Receipt {
            schema_version: 1,
            job: job.clone(),
            slicer_observations: json!({"slicer":{"name":"Bambu Studio","version":"archived-02.09.02.62","raw":"PRIVATE"},"plates":plates,"raw":"PRIVATE"}),
            artifacts: files
                .iter()
                .map(|(name, bytes)| {
                    (
                        name.clone(),
                        ArtifactRecord {
                            byte_length: bytes.len(),
                            sha256: sha(bytes),
                        },
                    )
                })
                .collect(),
        };
        let receipt_bytes = serde_json::to_vec(&receipt).unwrap();
        files.insert("receipt.json".into(), receipt_bytes.clone());
        for (name, bytes) in files {
            let stored = if defect == "gcode" && name == "plate_2.gcode" {
                b"changed G-code".to_vec()
            } else {
                bytes.clone()
            };
            conn.execute(
                "INSERT INTO slice_artifacts(slice_id,name,content,sha256) VALUES (?1,?2,?3,?4)",
                params![SLICE, name, stored, sha(&bytes)],
            )
            .unwrap();
        }
        if state == "ready" {
            conn.execute(
                "UPDATE slice_jobs SET state='ready',receipt_sha256=?2 WHERE id=?1",
                params![SLICE, sha(&receipt_bytes)],
            )
            .unwrap();
        } else if state == "failed" {
            conn.execute(
                "UPDATE slice_jobs SET state='failed',failure='synthetic' WHERE id=?1",
                [SLICE],
            )
            .unwrap();
        }
        (conn, job)
    }

    #[test]
    fn session_slice_history_pages_ready_ids_without_loading_archives() {
        let (conn, job) = fixture("ready", "", false);
        let first = "00000000-0000-4000-8000-000000000001";
        let last = "99999999-9999-4999-8999-999999999999";
        // Directory-only metadata fixtures intentionally have no artifact body:
        // discovery must not load G-code, confirm, queue or validate an archive.
        for id in [last, first] {
            conn.execute(
                "INSERT INTO slice_jobs(id,approval_id,plan,state,receipt_sha256) VALUES (?1,?2,?3,'ready','synthetic-directory-receipt')",
                params![id, APPROVAL, serde_json::to_string(&job.plan).unwrap()],
            ).unwrap();
        }
        conn.execute(
            "INSERT INTO slice_jobs(id,approval_id,plan,state,failure) VALUES (?1,?2,?3,'failed','synthetic')",
            params![Uuid::new_v4().to_string(), APPROVAL, serde_json::to_string(&job.plan).unwrap()],
        ).unwrap();
        let mut after = None;
        for (expected, next) in [(first, Some(first)), (SLICE, Some(SLICE)), (last, None)] {
            let page = session_slices(&conn, SID, SlicePage { after, limit: 1 }).unwrap();
            assert_eq!(
                page,
                json!({"items":[{"slice_id":expected,"preview_id":PID,"session_id":SID}],"next_after":next})
            );
            after = page["next_after"].as_str().map(str::to_owned);
        }
        assert_eq!(
            session_slices(
                &conn,
                SID,
                SlicePage {
                    after: Some(last.into()),
                    limit: 100
                }
            )
            .unwrap(),
            json!({"items":[],"next_after":null})
        );
        let page = session_slices(&conn, SID, SlicePage::default()).unwrap();
        assert_eq!(
            page["items"]
                .as_array()
                .unwrap()
                .iter()
                .map(|item| item["slice_id"].as_str().unwrap())
                .collect::<Vec<_>>(),
            [first, SLICE, last]
        );
        assert!(page["next_after"].is_null());
        assert_eq!(SlicePage::default().limit, 100);
        assert_eq!(
            conn.query_row("SELECT COUNT(*) FROM slice_confirmations", [], |row| row
                .get::<_, i64>(0))
                .unwrap(),
            0
        );
    }

    #[test]
    fn session_slice_history_scopes_ownership_and_rejects_unknown_or_invalid_page() {
        let (conn, job) = fixture("ready", "", false);
        let other_attempt = Uuid::new_v4().to_string();
        let other_preview = Uuid::new_v4().to_string();
        let other_approval = Uuid::new_v4().to_string();
        let other_slice = Uuid::new_v4().to_string();
        conn.execute("INSERT INTO attempts(id,session_id,input_revision,goal,workspace_path) VALUES (?1,?2,1,'synthetic directory fixture','/synthetic-directory-other')", params![other_attempt, OTHER]).unwrap();
        conn.execute("INSERT INTO previews(id,session_id,attempt_id,input_revision,source_python,parameters,geometry_refs,stl,sha256) VALUES (?1,?2,?3,1,'synthetic directory fixture','{}','[]',X'00','synthetic')", params![other_preview, OTHER, other_attempt]).unwrap();
        conn.execute("INSERT INTO preview_snapshots(preview_id,cad_identity,manifest_sha256) VALUES (?1,'{}','synthetic')", [&other_preview]).unwrap();
        conn.execute("INSERT INTO model_approvals(id,preview_id,manifest_sha256,model_stl_sha256) VALUES (?1,?2,'synthetic','synthetic')", params![other_approval, other_preview]).unwrap();
        conn.execute("INSERT INTO slice_jobs(id,approval_id,plan,state,receipt_sha256) VALUES (?1,?2,?3,'ready','synthetic-directory-receipt')", params![other_slice, other_approval, serde_json::to_string(&job.plan).unwrap()]).unwrap();
        for (sid, preview, slice) in [
            (SID, PID, SLICE),
            (OTHER, other_preview.as_str(), other_slice.as_str()),
        ] {
            assert_eq!(
                session_slices(&conn, sid, SlicePage::default()).unwrap(),
                json!({"items":[{"session_id":sid,"preview_id":preview,"slice_id":slice}],"next_after":null})
            );
        }
        let missing =
            session_slices(&conn, &Uuid::new_v4().to_string(), SlicePage::default()).unwrap_err();
        assert_eq!((missing.status, missing.code), (404, "not_found"));
        for page in [
            SlicePage {
                after: None,
                limit: 0,
            },
            SlicePage {
                after: None,
                limit: 1001,
            },
            SlicePage {
                after: Some("not-an-id".into()),
                limit: 1,
            },
            SlicePage {
                after: Some("".into()),
                limit: 1,
            },
        ] {
            let error = session_slices(&conn, SID, page).unwrap_err();
            assert_eq!((error.status, error.code), (422, "bad_input"));
        }
        assert!(
            session_slices(
                &conn,
                SID,
                SlicePage {
                    after: None,
                    limit: 1000
                }
            )
            .is_ok()
        );
        assert!(serde_json::from_value::<SlicePage>(json!({"latest":true})).is_err());
    }

    #[test]
    fn historical_second_plate_uses_exact_archive_and_redacts_only_projected_strings() {
        let (conn, job) = fixture("ready", "", true);
        let value = feedback_plate(&conn, SID, PID, SLICE, 2).unwrap();
        assert_eq!(value["slice_id"], SLICE);
        assert_eq!(value["execution_kind"], "slice_job");
        assert_eq!(value["plate_number"], 2);
        assert_eq!(value["selected_plate"]["orientation"], "flipped_x");
        assert_eq!(value["selected_plate"]["estimated_seconds"]["value"], 200);
        assert_eq!(value["selected_plate"]["warning"], "[REDACTED]");
        assert_eq!(
            value["effective_config"]["nozzle_diameter"],
            json!(["0.4", "0.4"])
        );
        assert_eq!(value["slicer"]["version"], "archived-02.09.02.62");
        assert_eq!(value["source_commit_id"], "a".repeat(40));
        assert_eq!(
            value["approval"]["model_stl_sha256"],
            job.approval.model_stl_sha256
        );
        assert_eq!(
            value["artifacts"]["gcode"]["sha256"],
            sha(b"PRIVATE SYNTHETIC GCODE 2")
        );
        assert!(value["confirmation"].is_null());
        for private in [
            "PRIVATE",
            "SYNTHETIC CREDENTIAL",
            "machine_start_gcode",
            "raw_tool",
        ] {
            assert!(!value.to_string().contains(private));
        }
        assert_eq!(
            conn.query_row("SELECT state FROM slice_jobs WHERE id=?1", [LATER], |r| {
                r.get::<_, String>(0)
            })
            .unwrap(),
            "running"
        );
        let confirmation_id = "88888888-8888-4888-8888-888888888888";
        conn.execute(
            "INSERT INTO slice_confirmations(id,slice_id,receipt_sha256) VALUES (?1,?2,?3)",
            params![confirmation_id, SLICE, value["receipt_sha256"].as_str()],
        )
        .unwrap();
        assert_eq!(
            feedback_plate(&conn, SID, PID, SLICE, 2).unwrap()["confirmation"]["id"],
            confirmation_id
        );
    }

    #[test]
    fn wrong_plate_other_session_and_other_preview_are_rejected() {
        let (conn, _) = fixture("ready", "", true);
        for plate in [0, 3] {
            assert_eq!(
                feedback_plate(&conn, SID, PID, SLICE, plate)
                    .unwrap_err()
                    .status,
                422
            );
        }
        assert_eq!(
            feedback_plate(&conn, OTHER, PID, SLICE, 2)
                .unwrap_err()
                .status,
            422
        );
        let other_preview = "99999999-9999-4999-8999-999999999999";
        conn.execute("INSERT INTO previews(id,session_id,attempt_id,input_revision,source_python,parameters,geometry_refs,stl,sha256) VALUES (?1,?2,?3,1,'private','{}','[]',x'01','synthetic')",params![other_preview,SID,AID]).unwrap();
        assert_eq!(
            feedback_plate(&conn, SID, other_preview, SLICE, 2)
                .unwrap_err()
                .status,
            422
        );
    }

    #[test]
    fn mandatory_plate_input_and_real_archive_byte_bindings_are_checked() {
        for defect in ["plate", "input", "gcode", "stl"] {
            let (conn, _) = fixture("ready", defect, true);
            assert_eq!(
                feedback_plate(&conn, SID, PID, SLICE, 2)
                    .unwrap_err()
                    .status,
                409,
                "{defect}"
            );
        }
    }

    #[test]
    fn optional_old_summary_fields_are_unavailable_without_installation_fallback() {
        let (conn, _) = fixture("ready", "", false);
        let value = feedback_plate(&conn, SID, PID, SLICE, 2).unwrap();
        assert!(value["effective_config"]["nozzle_diameter"].is_null());
        assert!(value["selected_plate"]["observed_model_bbox_mm"].is_null());
        assert_eq!(
            value["selected_plate"]["estimated_seconds"]["status"],
            "unavailable"
        );
        assert!(value["selected_plate"]["warning"].is_null());
        assert!(!value.to_string().contains("PRIVATE OPTIONAL"));
    }

    #[test]
    fn running_and_failed_jobs_do_not_claim_a_successful_plate() {
        for state in ["running", "failed"] {
            let (conn, _) = fixture(state, "", true);
            let error = feedback_plate(&conn, SID, PID, SLICE, 2).unwrap_err();
            assert_eq!(error.status, 409);
            assert_eq!(error.code, "slice_not_ready");
        }
    }
}
