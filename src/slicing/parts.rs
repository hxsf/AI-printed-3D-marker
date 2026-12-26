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
