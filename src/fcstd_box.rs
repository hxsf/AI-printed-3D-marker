//! Imported native dimensions are data, never program source. A message picks
//! one archived owner. The provider can only propose one numeric replacement.
use crate::{
    snapshot::hash,
    store::{Error, Result, parse},
};
use rusqlite::{Connection, params};
use serde::Deserialize;
use serde_json::{Value, json};

pub(crate) const GOAL: &str = "修改导入的 FreeCAD 长方体副本";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Change {
    field: String,
    expected_mm: f64,
    value_mm: f64,
}

pub(crate) struct Target {
    pub part: String,
    pub params: Value,
    pub identity: Value,
    pub bytes: Vec<u8>,
    pub revision: i64,
}

fn invalid() -> Error {
    Error::reference("请打开支持改参的导入修订，只勾选该版长方体的一条面或边标注。")
}

impl Target {
    pub fn read(db: &Connection, sid: &str, base: &str, tags: &Value) -> Result<Self> {
        let [tag] = tags.as_array().ok_or_else(invalid)?.as_slice() else {
            return Err(invalid());
        };
        let pick = &tag["source"]["annotation"]["reference"];
        if tag["source"]["kind"] != "annotation"
            || tag["preview_id"] != base
            || pick["preview_id"] != base
            || !matches!(pick["kind"].as_str(), Some("face" | "edge" | "part"))
        {
            return Err(invalid());
        }
        let entity = pick["entity_id"].as_str().ok_or_else(invalid)?;
        let owner = entity.split('/').next().ok_or_else(invalid)?;
        let (identity, rev, parameters, refs): (Value, i64, Value, Value) = db
            .query_row(
                "SELECT b.cad_identity,p.input_revision,p.parameters,p.geometry_refs
             FROM previews p JOIN preview_snapshots b ON p.id=b.preview_id
             WHERE p.session_id=?1 AND p.id=?2 AND p.source_python=''
               AND json_extract(b.cad_identity,'$.version')='fcstd-frozen-v1'",
                params![sid, base],
                |r| {
                    Ok((
                        parse(r.get(0)?)?,
                        r.get(1)?,
                        parse(r.get(2)?)?,
                        parse(r.get(3)?)?,
                    ))
                },
            )
            .map_err(|_| invalid())?;
        if !parameters["boxes"][owner].is_object()
            || !refs.as_array().is_some_and(|rs| {
                rs.iter()
                    .any(|item| item["kind"] == pick["kind"] && item["entity_id"] == entity)
            })
        {
            return Err(invalid());
        }
        let (_, _, manifest) = crate::source_edit::verified_geometry(db, base, &identity)?;
        let name = if rev == 1 {
            "origin.FCStd"
        } else {
            "model.FCStd"
        };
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
        Ok(Self {
            part: owner.into(),
            identity,
            params: parameters,
            bytes,
            revision: rev,
        })
    }

    pub fn bound(db: &Connection, row: &Value) -> Result<(Self, String)> {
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
        Ok((Self::read(db, sid, base, &tags)?, text))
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
        expected["boxes"][&self.part][field] = edit["value_mm"].clone();
        Ok(expected)
    }

    pub fn edit(&self, change: Change) -> Option<Value> {
        let Change {
            field,
            expected_mm,
            value_mm,
        } = change;
        if !matches!(field.as_str(), "Length" | "Width" | "Height")
            || self.params["boxes"][&self.part][&field].as_f64()? != expected_mm
            || !(0.1..=1000.).contains(&value_mm)
            || (value_mm - expected_mm).abs() < 1e-6
        {
            return None;
        }
        Some(
            json!({"base":self.identity["preview_id"], "parent_sha256":hash(&self.bytes),
            "part":self.part, "field":field,"expected_mm":expected_mm,"value_mm":value_mm}),
        )
    }
}
