//! First-part projects from frozen model source or an explicit file import.
use crate::store::{Error, Result};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::BTreeMap;
pub const ENTRYPOINT: &str = "model.py";
pub const MANAGED_ROOT: &str = "managed-source-root/v1";

pub(crate) const NATIVE_VERSION: &str = "managed-freecad-v1";

#[derive(Clone, Copy, Default, Deserialize, Serialize)]
#[serde(rename_all = "lowercase")]
pub(crate) enum SourceEngine {
    Freecad,
    #[default]
    Cadquery,
}

/// Frozen by the API after an explicit tool call or a confirmed source import. The coordinator writes
/// these bytes without importing them. Only the disposable runner imports.
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ManagedRoot {
    schema: String,
    #[serde(default)]
    engine: SourceEngine,
    model_py: String,
}

impl ManagedRoot {
    // The existing checkpoint is local. Larger attachments must not raise
    // the one-call generation budget or the limit for CadQuery roots.
    pub(crate) const MAX_FILE_BYTES: usize = 64 * 1024;
    pub(crate) const MAX_GENERATED_BYTES: usize = 4096;

    pub(crate) fn new(engine: SourceEngine, model_py: String) -> Option<Self> {
        (!model_py.trim().is_empty()
            && model_py.len()
                <= match engine {
                    SourceEngine::Freecad => Self::MAX_FILE_BYTES,
                    SourceEngine::Cadquery => Self::MAX_GENERATED_BYTES,
                }
            && !model_py.contains('\0'))
        .then(|| Self {
            schema: MANAGED_ROOT.into(),
            engine,
            model_py,
        })
    }

    pub(crate) fn freeze(&self, db: &rusqlite::Connection, id: &str) -> Result<()> {
        if db.execute(
            "UPDATE attempts SET checkpoint=?1 WHERE id=?2 AND checkpoint IS NULL AND base_preview_id IS NULL",
            rusqlite::params![serde_json::to_string(self)?, id],
        )? != 1 {
            return Err(Error::missing());
        }
        Ok(())
    }

    pub fn read(checkpoint: &Value) -> Option<Self> {
        if checkpoint["schema"] != MANAGED_ROOT {
            return None;
        }
        let saved: Self = serde_json::from_value(checkpoint.clone()).ok()?;
        Self::new(saved.engine, saved.model_py)
    }

    pub(crate) fn for_attempt(row: &Value) -> Option<Self> {
        crate::project_dialogue::ProjectDialogue::read(row["goal"].as_str()?)?;
        row["base_preview_id"].is_null().then_some(())?;
        Self::read(&row["checkpoint"])
    }

    pub fn files(self) -> BTreeMap<String, String> {
        BTreeMap::from([(ENTRYPOINT.into(), self.model_py)])
    }

    pub(crate) fn identity(&self, model_uid: &Value) -> Value {
        let version = match self.engine {
            SourceEngine::Freecad => NATIVE_VERSION,
            SourceEngine::Cadquery => "v1",
        };
        json!({"model_uid":model_uid,"part_id":"model","version":version})
    }

    pub(crate) fn verify_result(
        &self,
        model_uid: &Value,
        snapshot: &crate::snapshot::ValidatedSnapshot,
    ) -> Result<()> {
        let expected = self.identity(model_uid);
        if snapshot.source_python != self.model_py
            || expected
                .as_object()
                .unwrap()
                .iter()
                .any(|(k, v)| snapshot.identity[k] != *v)
        {
            return Err(Error::invalid(
                "Root snapshot must match the accepted source and session",
            ));
        }
        Ok(())
    }
}

// Snapshot decoding already verified inventory sizes and digests. Require
// the native producer's reopened document and that exact preview BREP.
pub(crate) fn verify_native(
    snapshot: &crate::snapshot::ValidatedSnapshot,
    target: Option<&crate::source_edit::SelectedPart>,
) -> Result<()> {
    let invalid = || Error::invalid("Missing native FreeCAD feature tree or mismatched readback");
    let file = snapshot
        .artifacts
        .iter()
        .find(|a| a.name == "model.FCStd")
        .ok_or_else(invalid)?;
    let readback = &snapshot.manifest["native"];
    if !file.bytes.starts_with(b"PK\x03\x04")
        || readback["sha256"] != file.sha256
        || readback["geometry_sha256"] != snapshot.identity["geometry_sha256"]
        || !snapshot.manifest["kernel"]["FreeCAD"].is_string()
    {
        return Err(invalid());
    }
    // The geometry index already binds each face and edge to a part in
    // the GLB. Match its ordered inventory to the reopened FCStd tips.
    let index: Value = serde_json::from_slice(
        &snapshot
            .artifacts
            .iter()
            .find(|a| a.name == "geometry-index.json")
            .ok_or_else(invalid)?
            .bytes,
    )
    .map_err(|_| invalid())?;
    if let Some(parts) = index.get("parts") {
        let parts = parts.as_array().ok_or_else(invalid)?;
        let tips = readback["parts"].as_array().ok_or_else(invalid)?;
        if !snapshot.manifest["base_preview_id"].is_null() {
            let expected = target.ok_or_else(invalid)?;
            if parts.len() != expected.parts.len()
                || parts
                    .iter()
                    .zip(&expected.parts)
                    .any(|(part, id)| part != id)
            {
                return Err(invalid());
            }
        }
        if !(2..=8).contains(&parts.len())
            || tips.len() != parts.len()
            || readback.get("tip").is_some()
            || readback.get("driver").is_some()
        {
            return Err(invalid());
        }
        let mut drivers = std::collections::BTreeSet::new();
        for (part, tip) in parts.iter().zip(tips) {
            let driver = tip["driver"].as_str().ok_or_else(invalid)?;
            if tip["tip"] != *part
                || !snapshot.parameters[driver].is_number()
                || !drivers.insert(driver)
            {
                return Err(invalid());
            }
        }
    } else if target.is_some()
        || readback.get("parts").is_some()
        || readback["tip"].as_str().is_none_or(str::is_empty)
        || readback["driver"].as_str().is_none_or(str::is_empty)
    {
        return Err(invalid());
    }
    Ok(())
}

pub(crate) fn initial_files(row: &Value) -> Option<BTreeMap<String, String>> {
    ManagedRoot::for_attempt(row).map(ManagedRoot::files)
}
