//! Project a frozen CAD version to per-part print inputs. No remeshing,
//! external paths, mutable selection or additional CAD process is involved.
use super::{sha, slice_mismatch};
use crate::{
    snapshot,
    store::{Error, Result, Store},
};
use rusqlite::{Connection, OptionalExtension};
use serde_json::{Value, json};
use std::collections::BTreeMap;

pub(super) struct PartMeshes {
    manifest_sha256: String,
    model_stl_sha256: String,
    meshes: BTreeMap<String, Vec<u8>>,
}

impl PartMeshes {
    pub(super) fn load(db: &Connection, preview: &str) -> Result<Self> {
        let (identity, manifest_sha256, model_stl_sha256, stl, manifest, index) = db
            .query_row(
                "SELECT s.cad_identity,s.manifest_sha256,p.sha256,p.stl,m.content,i.content
               FROM previews p JOIN preview_snapshots s ON s.preview_id=p.id
               JOIN snapshot_artifacts m ON m.preview_id=p.id AND m.name='manifest.json'
               JOIN snapshot_artifacts i ON i.preview_id=p.id AND i.name='geometry-index.json'
              WHERE p.id=?1 AND s.manifest_sha256=m.sha256",
                [preview],
                |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, Vec<u8>>(3)?,
                        r.get::<_, Vec<u8>>(4)?,
                        r.get::<_, Vec<u8>>(5)?,
                    ))
                },
            )
            .optional()?
            .ok_or_else(Error::missing)?;
        let manifest: Value = if sha(&manifest) == manifest_sha256 {
            serde_json::from_slice(&manifest)?
        } else {
            return Err(slice_mismatch());
        };
        let identity: Value = serde_json::from_str(&identity)?;
        let inventory = &manifest["artifacts"];
        if manifest["identity"] != identity || inventory["model.stl"]["sha256"] != model_stl_sha256
        {
            return Err(slice_mismatch());
        }
        snapshot::verify_file(&stl, &inventory["model.stl"], "model.stl")?;
        snapshot::verify_file(
            &index,
            &inventory["geometry-index.json"],
            "geometry-index.json",
        )?;
        let meshes = snapshot::print_meshes(&serde_json::from_slice(&index)?, &identity, &stl)?;
        Ok(Self {
            manifest_sha256,
            model_stl_sha256,
            meshes,
        })
    }
}

impl Store {
    pub(crate) fn print_parts(&self, preview: &str) -> Result<Value> {
        let source = PartMeshes::load(&*self.connection()?, preview)?;
        let parts = source.meshes.iter().map(|(part,bytes)| {
            json!({"part_id":part, "part_stl_sha256":sha(bytes), "triangle_count":(bytes.len()-84)/50})
        }).collect::<Vec<_>>();
        Ok(
            json!({"preview_id":preview,"manifest_sha256":source.manifest_sha256,
                  "model_stl_sha256":source.model_stl_sha256,"units":"mm","parts":parts}),
        )
    }
}

use super::{Approval, SliceJob, SlicePlan};

impl PartMeshes {
    fn approved(db: &Connection, approval: &Approval) -> Result<Self> {
        let parts = Self::load(db, &approval.preview_id)?;
        if parts.manifest_sha256 != approval.manifest_sha256
            || parts.model_stl_sha256 != approval.model_stl_sha256
        {
            return Err(slice_mismatch());
        }
        Ok(parts)
    }

    // A part ID is never a filename. The dispatch holds the exact bytes that
    // gave rise to its digest until the Worker returns the corresponding plate.
    pub(super) fn freeze(db: &Connection, job: &mut SliceJob) -> Result<Option<Self>> {
        if !job.plan.has_parts() {
            return Ok(None);
        }
        let parts = Self::approved(db, &job.approval)?;
        for plate in &mut job.plan.plates {
            let bytes = plate
                .part_id
                .as_ref()
                .and_then(|id| parts.meshes.get(id))
                .ok_or_else(|| Error::invalid("请为每盘选择已审批版本中的一个工件。"))?;
            plate.part_stl_sha256 = Some(sha(bytes));
        }
        Ok(Some(parts))
    }

    pub(super) fn inputs<'a>(&'a self, plan: &SlicePlan) -> Result<Vec<(String, &'a [u8])>> {
        plan.plates
            .iter()
            .enumerate()
            .map(|(i, plate)| {
                let data = plate
                    .part_id
                    .as_ref()
                    .and_then(|id| self.meshes.get(id))
                    .ok_or_else(slice_mismatch)?;
                if plate.part_stl_sha256.as_ref() != Some(&sha(data)) {
                    return Err(slice_mismatch());
                }
                Ok((format!("plate_{}.stl", i + 1), data.as_slice()))
            })
            .collect()
    }
}

impl SlicePlan {
    fn has_parts(&self) -> bool {
        self.plates
            .iter()
            .any(|p| p.part_id.is_some() || p.part_stl_sha256.is_some())
    }

    pub(super) fn validate_selection(&self) -> Result<()> {
        if self.has_parts()
            && self.plates.iter().any(|p| {
                p.part_stl_sha256.is_some()
                    || p.part_id
                        .as_ref()
                        .is_none_or(|s| s.is_empty() || s.len() > 100)
            })
        {
            return Err(Error::invalid(
                "分件时每盘须选择一个工件。网格摘要由服务器生成。",
            ));
        }
        Ok(())
    }

    pub(super) fn matches_submission(&self, requested: &Self) -> bool {
        let mut original = self.clone();
        for p in &mut original.plates {
            p.part_stl_sha256 = None;
        }
        &original == requested
    }
}

pub(super) fn verify_plates(
    job: &SliceJob,
    observations: &Value,
    parts: Option<&PartMeshes>,
    mut read: impl FnMut(&str) -> Result<Value>,
) -> Result<()> {
    if !job.plan.has_parts() {
        return Ok(());
    }
    let parts = parts.ok_or_else(slice_mismatch)?;
    let observed = observations["plates"]
        .as_array()
        .ok_or_else(slice_mismatch)?;
    if observed.len() != job.plan.plates.len() {
        return Err(slice_mismatch());
    }
    let inputs = parts.inputs(&job.plan)?;
    for (i, (plate, result)) in job.plan.plates.iter().zip(observed).enumerate() {
        let file = format!("plate_{}-input.json", i + 1);
        let input = read(&file)?;
        let triangle_count = (inputs[i].1.len() - 84) / 50;
        if input["slice_id"] != job.slice_id
            || input["approval"] != json!(job.approval)
            || result["input_artifact"] != file
            || result["gcode_artifact"] != format!("plate_{}.gcode", i + 1)
            || [result, &input["placement"]].iter().any(|p| {
                p["plate"] != i + 1
                    || p["center_mm"] != json!(plate.center_mm)
                    || p["orientation"] != json!(plate.orientation)
                    || p["part_id"] != json!(plate.part_id)
                    || p["part_stl_sha256"] != json!(plate.part_stl_sha256)
                    || p["triangle_count"] != triangle_count
            })
        {
            return Err(slice_mismatch());
        }
    }
    Ok(())
}

pub(super) fn verify_archive(db: &Connection, receipt: &super::Receipt) -> Result<()> {
    let job = &receipt.job;
    if !job.plan.has_parts() {
        return Ok(());
    }
    let parts = PartMeshes::approved(db, &job.approval).map_err(|_| slice_mismatch())?;
    verify_plates(job, &receipt.slicer_observations, Some(&parts), |name| {
        let (data, digest) =
            super::get_artifact(db, &job.slice_id, name).map_err(super::archive_error)?;
        if receipt
            .artifacts
            .get(name)
            .is_none_or(|a| a.sha256 != digest || a.byte_length != data.len())
            || sha(&data) != digest
        {
            return Err(slice_mismatch());
        }
        serde_json::from_slice(&data).map_err(|_| slice_mismatch())
    })
}
