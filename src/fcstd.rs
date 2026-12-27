//! An archived FCStd supplies geometry, never executable source.
//! Infer edit capability separately from the right to inspect the selected geometry.
use crate::{
    snapshot::{hash, indexed_parts},
    source_edit::{Picks, verified_geometry},
    store::{Error, Result, parse},
};
use rusqlite::{Connection, params};
use serde::Deserialize;
use serde_json::{Value, json};

pub(crate) const GOAL: &str = "查看或调整导入的 FreeCAD 工件";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Change {
    field: String,
    expected_mm: f64,
    value_mm: f64,
}

impl Change {
    // The worker checks against the geometry already shown to the model.
    // Target::edit / refine still recheck the actual archived document.
    pub(crate) fn proposal(
        arguments: &str,
        input: &Value,
    ) -> std::result::Result<Value, &'static str> {
        let change: Self = serde_json::from_str(arguments)
            .map_err(|_| "Use field, expected_mm and value_mm. Dimensions are numbers.")?;
        let selected = &input["selected_box"];
        if !matches!(change.field.as_str(), "Length" | "Width" | "Height")
            || selected
                .get("field")
                .is_some_and(|lock| lock != &change.field)
        {
            return Err("Use a field offered by set_box_dimension on this part.");
        }
        if selected["mm"][&change.field].as_f64() != Some(change.expected_mm) {
            return Err("Use the current selected_box.mm value for expected_mm.");
        }
        if !(0.1..=1000.).contains(&change.value_mm)
            || (change.expected_mm - change.value_mm).abs() < 1e-6
            || input["built"]["from_parent"]["before_mm"]
                .as_f64()
                .is_some_and(|old| (old - change.value_mm).abs() < 1e-6)
        {
            return Err(
                "Choose 0.1 to 1000 mm, different from the current and original values, or ask.",
            );
        }
        Ok(
            json!({"field":change.field, "expected_mm":change.expected_mm, "value_mm":change.value_mm}),
        )
    }
}

pub(crate) struct Target {
    editable: Option<String>,
    params: Value,
    pub identity: Value,
    pub bytes: Vec<u8>,
    pub revision: i64,
}

fn invalid() -> Error {
    Error::reference("请打开导入的 FreeCAD 修订，重新勾选同版标注。")
}

impl Target {
    pub fn read(db: &Connection, sid: &str, base: &str, tags: &Value) -> Result<(Self, Picks)> {
        let tags = tags.as_array().ok_or_else(invalid)?;
        let (identity, rev, parameters, root): (Value, i64, Value, bool) = db
            .query_row(
                "SELECT b.cad_identity,p.input_revision,p.parameters,p.base_preview_id IS NULL
                 FROM previews p JOIN preview_snapshots b ON p.id=b.preview_id
                 WHERE p.session_id=?1 AND p.id=?2 AND p.source_python=''
                   AND json_extract(b.cad_identity,'$.version')='fcstd-frozen-v1'",
                params![sid, base],
                |r| Ok((parse(r.get(0)?)?, r.get(1)?, parse(r.get(2)?)?, r.get(3)?)),
            )
            .map_err(|_| invalid())?;
        let (_, index, manifest) = verified_geometry(db, base, &identity)?;
        let names = indexed_parts(&index, identity["part_id"].as_str().ok_or_else(invalid)?)?;
        let labels = parameters["part_labels"].as_object().ok_or_else(invalid)?;
        if names.len() != labels.len() || names.iter().any(|name| !labels.contains_key(*name)) {
            return Err(invalid());
        }
        let parts = names.into_iter().map(String::from).collect();
        let picks = Picks::from_geometry(base, &index, &manifest, tags.iter(), parts)?;
        let editable = match picks.owners.as_slice() {
            [part] if parameters["boxes"][part].is_object() => Some(part.clone()),
            _ => None,
        };
        let name = if root { "origin.FCStd" } else { "model.FCStd" };
        let bytes: Vec<u8> = db.query_row(
            "SELECT content FROM snapshot_artifacts WHERE preview_id=?1 AND name=?2 AND sha256=?3",
            params![base, name, manifest["source"]["sha256"].as_str()],
            |r| r.get(0),
        )?;
        if manifest["parameters"] != parameters
            || manifest["source"]["kind"] != "frozen_fcstd"
            || manifest["source"]["path"] != name
            || manifest["source"]["sha256"] != hash(&bytes)
            || manifest["artifacts"][name]["sha256"] != manifest["source"]["sha256"]
        {
            return Err(invalid());
        }
        Ok((
            Self {
                editable,
                identity,
                params: parameters,
                bytes,
                revision: rev,
            },
            picks,
        ))
    }

    pub fn bound(db: &Connection, row: &Value) -> Result<(Self, String, Picks)> {
        let sid = row["session_id"].as_str().ok_or_else(invalid)?;
        let base = row["base_preview_id"].as_str().ok_or_else(invalid)?;
        let (tags, text) = db.query_row(
            "SELECT m.attachments,m.text FROM conversation_source_inputs i
             JOIN conversation_messages m ON m.id=i.message_id
             WHERE i.attempt_id=?1 AND m.session_id=?2
               AND json_extract(i.outcome,'$.decision')='fcstd_parameter'
               AND json_extract(i.outcome,'$.attempt_id')=?1
               AND json_extract(i.context,'$.base_preview_id')=?3
               AND json_type(i.context,'$.source_commit_id')='null'
               AND json_extract(i.context,'$.expected_input_revision')+1=?4",
            params![
                row["id"].as_str(),
                sid,
                base,
                row["input_revision"].as_i64()
            ],
            |r| Ok((parse(r.get(0)?)?, r.get(1)?)),
        )?;
        let (target, picks) = Self::read(db, sid, base, &tags)?;
        Ok((target, text, picks))
    }

    pub fn selected_box(&self) -> Option<Value> {
        let part = self.editable.as_deref()?;
        Some(json!({"part":part, "mm":self.params["boxes"][part]}))
    }

    pub fn expected_parameters(&self, edit: &Value) -> Result<Value> {
        let field = edit["field"].as_str().ok_or_else(invalid)?;
        let change = Change {
            field: field.into(),
            expected_mm: edit["expected_mm"].as_f64().ok_or_else(invalid)?,
            value_mm: edit["value_mm"].as_f64().ok_or_else(invalid)?,
        };
        if self.edit(change).as_ref() != Some(edit) {
            return Err(invalid());
        }
        let mut expected = self.params.clone();
        expected["boxes"][self.editable.as_deref().ok_or_else(invalid)?][field] =
            edit["value_mm"].clone();
        Ok(expected)
    }

    // A refinement changes the same field again. Verify its old value on
    // the draft and reconstruct a single edit against the immutable import.
    pub fn refine(&self, applied: &Value, mut change: Change) -> Result<Value> {
        self.expected_parameters(applied)?;
        if applied["field"] != change.field
            || applied["value_mm"].as_f64() != Some(change.expected_mm)
            || (change.value_mm - change.expected_mm).abs() < 1e-6
        {
            return Err(invalid());
        }
        change.expected_mm = applied["expected_mm"].as_f64().ok_or_else(invalid)?;
        self.edit(change).ok_or_else(invalid)
    }

    pub fn edit(&self, change: Change) -> Option<Value> {
        let part = self.editable.as_deref()?;
        let Change {
            field,
            expected_mm,
            value_mm,
        } = change;
        if !matches!(field.as_str(), "Length" | "Width" | "Height")
            || self.params["boxes"][part][&field].as_f64()? != expected_mm
            || !(0.1..=1000.).contains(&value_mm)
            || (value_mm - expected_mm).abs() < 1e-6
        {
            return None;
        }
        Some(
            json!({"base":self.identity["preview_id"], "parent_sha256":hash(&self.bytes),
            "part":part, "field":field,"expected_mm":expected_mm,"value_mm":value_mm}),
        )
    }
}
