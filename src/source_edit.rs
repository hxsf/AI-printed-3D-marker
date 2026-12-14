//! Bounded source mutations shared by the trusted Agent and the API.
use crate::{
    contract::{ClarificationNeed, ParameterEdit, StartAttempt},
    snapshot::safe_name,
    source_checkpoint::{MAX_SOURCE_BYTES, SourceCheckpoint},
    source_git::{source_commit, verified_tree},
    source_scope,
    store::{Error, Result, Store, fence},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use rusqlite::OptionalExtension;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};

pub const COMMAND: &str = "edit_cad_source";
pub const WORKFLOW: &str = "cad-source-edit/v1";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct StartSourceEdit {
    pub expected_input_revision: i64,
    pub base_preview_id: String,
    pub edits: Vec<SourceEdit>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct StartSourceDialogue {
    pub expected_input_revision: i64,
    pub base_preview_id: String,
    pub text: String,
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "tool", rename_all = "snake_case", deny_unknown_fields)]
pub enum SourceObservation {
    CreateSourceFile {
        path: String,
        sha256: String,
        byte_length: usize,
    },
    ListSource {
        source_commit_id: String,
        file_count: usize,
    },
    ReadSource {
        path: String,
        first_line: usize,
        last_line: usize,
        sha256: String,
    },
    PatchSource {
        path: String,
        sha256: String,
    },
}

#[derive(Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum SourceEdit {
    Create {
        path: String,
        text: String,
    },
    Replace {
        path: String,
        before: String,
        after: String,
    },
}

impl SourceEdit {
    pub fn path(&self) -> &str {
        match self {
            Self::Create { path, .. } | Self::Replace { path, .. } => path,
        }
    }

    pub fn apply(&self, source: Option<&str>) -> Result<String> {
        match (self, source) {
            (Self::Create { text, .. }, None) => Ok(text.clone()),
            (Self::Replace { before, after, .. }, Some(source))
                if unique_fragment(source, before) =>
            {
                Ok(source.replacen(before, after, 1))
            }
            _ => Err(Error::new(
                422,
                "source_edit_conflict",
                "Create needs a new path; replace needs one exact match",
            )),
        }
    }
}

pub(crate) fn unique_fragment(source: &str, fragment: &str) -> bool {
    let Some(first_character) = fragment.chars().next() else {
        return false;
    };
    source
        .find(fragment)
        .is_some_and(|start| !source[start + first_character.len_utf8()..].contains(fragment))
}

/// A saved message selection is reference evidence, never a replacement source base.
#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct SourceEvidence {
    pub attachment: Value,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source_commit_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cad_identity: Option<Value>,
}

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct SourceMessageClarification {
    pub attempt_id: String,
    pub need: ClarificationNeed,
    pub text: String,
}

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct SourceMessage {
    pub message_id: i64,
    pub attachments: Vec<SourceEvidence>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub clarification: Option<SourceMessageClarification>,
}

impl SourceMessage {
    fn validate(&self) -> Result<()> {
        if self.message_id <= 0 || self.attachments.len() > 16 {
            return Err(Error::invalid(
                "Source dialogue needs a saved message selection",
            ));
        }
        let mut ids = BTreeSet::new();
        for evidence in &self.attachments {
            let item = &evidence.attachment;
            let id = item["id"].as_str().filter(|id| !id.is_empty());
            let preview = item["preview_id"].as_str().filter(|id| !id.is_empty());
            if id.is_none()
                || !ids.insert(id)
                || preview.is_none()
                || (item["source"]["kind"] == "annotation"
                    && item["source"]["annotation"]["reference"]["preview_id"]
                        != item["preview_id"])
                || evidence
                    .cad_identity
                    .as_ref()
                    .is_some_and(|identity| !identity.is_object())
            {
                return Err(Error::reference(
                    "Source evidence must retain its original preview",
                ));
            }
        }
        if let Some(previous) = &self.clarification
            && (uuid::Uuid::parse_str(&previous.attempt_id).is_err()
                || !previous.need.is_source()
                || previous.text.len() > 2_048)
        {
            return Err(Error::invalid(
                "Source clarification must name a prior source dialogue",
            ));
        }
        Ok(())
    }
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct SourceGoal {
    pub command: String,
    pub source_commit_id: String,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub edits: Vec<SourceEdit>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub text: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub message: Option<SourceMessage>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) parameter: Option<ParameterEdit>,
}

impl SourceGoal {
    pub(crate) fn for_parameter(
        commit: String,
        edit: SourceEdit,
        parameter: ParameterEdit,
    ) -> Self {
        Self {
            command: COMMAND.into(),
            source_commit_id: commit,
            edits: vec![edit],
            text: None,
            message: None,
            parameter: Some(parameter),
        }
    }

    pub fn read(goal: &str) -> Option<Self> {
        serde_json::from_str::<Self>(goal)
            .ok()
            .filter(|goal| goal.command == COMMAND)
    }

    pub fn validate(&self) -> Result<()> {
        if self.parameter.is_some()
            && (self.text.is_some() || self.message.is_some() || self.edits.len() != 1)
        {
            return Err(Error::invalid(
                "A source parameter requires one direct patch without dialogue evidence",
            ));
        }
        if let Some(message) = &self.message {
            if self.text.is_none() {
                return Err(Error::invalid(
                    "Message evidence requires source dialogue text",
                ));
            }
            message.validate()?;
        }
        match self.text.as_deref() {
            Some(text) if self.edits.is_empty() && text.len() <= 2_048 => Ok(()),
            Some(_) => Err(Error::invalid(
                "Supply source dialogue text up to 2 KiB without patches",
            )),
            None => validate_edits(&self.edits),
        }
    }
}

#[cfg(test)]
mod message_tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn message_reference_round_trip_keeps_old_preview_and_selected_commit_distinct() {
        let value = json!({
            "command": COMMAND,
            "source_commit_id": "a".repeat(40),
            "text": "通孔半径改为 1.9 mm",
            "message": {
                "message_id": 1,
                "attachments": [{
                    "attachment": {
                        "id": "selected-note", "preview_id": "historical-preview",
                        "source": {"kind":"annotation", "annotation": {
                            "reference": {"preview_id":"historical-preview", "kind":"face", "entity_id":"fan-seat/face-0011"}
                        }}
                    },
                    "source_commit_id": "b".repeat(40),
                    "cad_identity": {"preview_id":"historical-cad-preview"}
                }]
            }
        });
        let goal = SourceGoal::read(&value.to_string()).unwrap();
        goal.validate().unwrap();
        assert_eq!(serde_json::to_value(goal).unwrap(), value);
    }

    #[test]
    fn message_reference_rejects_a_rebound_preview() {
        let goal = SourceGoal::read(
            &json!({
                "command": COMMAND,
                "source_commit_id": "a".repeat(40),
                "text": "通孔半径改为 1.9 mm",
                "message": {
                    "message_id": 1,
                    "attachments": [{"attachment": {
                        "id": "selected-note", "preview_id": "new-preview",
                        "source": {"kind":"annotation", "annotation": {
                            "reference": {"preview_id":"old-preview"}
                        }}
                    }}]
                }
            })
            .to_string(),
        )
        .unwrap();
        assert!(goal.validate().is_err());
    }
}

fn validate_edits(edits: &[SourceEdit]) -> Result<()> {
    let mut paths = BTreeSet::new();
    if edits.is_empty() || edits.len() > 12 {
        return Err(Error::invalid("Provide between 1 and 12 source edits"));
    }
    for edit in edits {
        validate_edit(edit)?;
        if !paths.insert(edit.path()) {
            return Err(Error::invalid(
                "Edit each Python file once in a direct source request",
            ));
        }
    }
    Ok(())
}

pub fn validate_edit(edit: &SourceEdit) -> Result<()> {
    validate_source_path(edit.path())?;
    match edit {
        SourceEdit::Create { text, .. } if !text.trim().is_empty() => Ok(()),
        SourceEdit::Replace { before, after, .. } if !before.is_empty() && before != after => {
            Ok(())
        }
        _ => Err(Error::invalid("Source edits must change text")),
    }
}

pub fn validate_source_path(path: &str) -> Result<()> {
    safe_name(path)?;
    if !path.ends_with(".py") || path.split('/').any(|part| part.starts_with('.')) {
        return Err(Error::invalid(
            "Edits require visible project-relative Python files",
        ));
    }
    Ok(())
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct BuildSource {
    pub input_revision: i64,
    pub files: BTreeMap<String, String>,
    #[serde(default)]
    pub tool_call_id: Option<String>,
}

pub(crate) fn is_source_goal(goal: &str) -> bool {
    SourceGoal::read(goal).is_some()
        || crate::source_project::ProjectGoal::read(goal).is_some()
        || crate::project_dialogue::ProjectDialogue::read(goal).is_some()
}

#[derive(Serialize)]
#[serde(untagged)]
pub(crate) enum BuildIdentity {
    Existing { base_identity: Value },
    Initial { root_identity: Value },
}

#[derive(Serialize)]
pub(crate) struct ParameterDiffBase {
    pub identity: Value,
    pub brep_base64: String,
    pub brep_sha256: String,
}

impl ParameterDiffBase {
    pub(crate) fn read(
        conn: &rusqlite::Connection,
        preview: &str,
        identity: &Value,
    ) -> Result<Self> {
        let invalid = || {
            Error::new(
                422,
                "parameter_diff_base",
                "Parameter comparison requires the verified single-part base BREP",
            )
        };
        let artifact =
            |name: &str, limit: usize| -> Result<Vec<u8>> {
                let (bytes, digest): (Vec<u8>, String) = conn.query_row(
                "SELECT content,sha256 FROM snapshot_artifacts WHERE preview_id=?1 AND name=?2",
                [preview, name], |row| Ok((row.get(0)?, row.get(1)?)),
            ).optional()?.ok_or_else(invalid)?;
                if bytes.len() > limit || crate::snapshot::hash(&bytes) != digest {
                    return Err(invalid());
                }
                Ok(bytes)
            };
        let brep = artifact("model.brep", 4 * 1024 * 1024)?;
        let index = artifact("geometry-index.json", 1024 * 1024)?;
        let manifest = artifact("manifest.json", 128 * 1024)?;
        let bound_manifest: String = conn.query_row(
            "SELECT manifest_sha256 FROM preview_snapshots WHERE preview_id=?1",
            [preview],
            |row| row.get(0),
        )?;
        if crate::snapshot::hash(&manifest) != bound_manifest {
            return Err(invalid());
        }
        let manifest: Value = serde_json::from_slice(&manifest).map_err(|_| invalid())?;
        let index_value: Value = serde_json::from_slice(&index).map_err(|_| invalid())?;
        let matches_inventory = |name: &str, bytes: &[u8]| {
            manifest["artifacts"][name]["sha256"] == crate::snapshot::hash(bytes)
                && manifest["artifacts"][name]["bytes"].as_u64() == Some(bytes.len() as u64)
        };
        let digest = crate::snapshot::hash(&brep);
        if brep.is_empty()
            || manifest["schema"] != "cad-sample-snapshot/v1"
            || manifest["identity"] != *identity
            || identity["geometry_sha256"] != digest
            || index_value["schema"] != "cad-geometry-index/v1"
            || index_value["identity"] != *identity
            || index_value["units"] != "mm"
            || index_value.get("parts").is_some()
            || !matches_inventory("model.brep", &brep)
            || !matches_inventory("geometry-index.json", &index)
        {
            return Err(invalid());
        }
        Ok(Self {
            identity: identity.clone(),
            brep_base64: STANDARD.encode(brep),
            brep_sha256: digest,
        })
    }
}

#[derive(Serialize)]
pub(crate) struct BuildJob {
    #[serde(flatten)]
    pub identity: BuildIdentity,
    pub files: BTreeMap<String, String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub parameter_diff_base: Option<ParameterDiffBase>,
}

impl Store {
    pub(crate) fn source_edit_goal(
        &self,
        sid: &str,
        input: StartSourceEdit,
    ) -> Result<StartAttempt> {
        self.start_source_goal(
            sid,
            input.expected_input_revision,
            input.base_preview_id,
            input.edits,
            None,
        )
    }

    pub(crate) fn source_dialogue_goal(
        &self,
        sid: &str,
        input: StartSourceDialogue,
    ) -> Result<StartAttempt> {
        self.start_source_goal(
            sid,
            input.expected_input_revision,
            input.base_preview_id,
            Vec::new(),
            Some(input.text),
        )
    }

    fn start_source_goal(
        &self,
        sid: &str,
        expected_input_revision: i64,
        base_preview_id: String,
        edits: Vec<SourceEdit>,
        text: Option<String>,
    ) -> Result<StartAttempt> {
        if self.session(sid)?["state"] != "idle" {
            return Err(Error::new(409, "agent_busy", "Wait for the active attempt"));
        }
        if self.preview(&base_preview_id)?["session_id"] != sid {
            return Err(Error::reference("Source base must belong to this session"));
        }
        let conn = self.connection()?;
        let commit = source_commit(&conn, &base_preview_id)?.ok_or_else(|| {
            Error::new(
                422,
                "source_unavailable",
                "Select a preview with archived source",
            )
        })?;
        let goal = SourceGoal {
            command: COMMAND.into(),
            source_commit_id: commit,
            edits,
            text,
            message: None,
            parameter: None,
        };
        goal.validate()?;
        Ok(StartAttempt {
            expected_input_revision,
            base_preview_id: Some(base_preview_id),
            goal: serde_json::to_string(&goal)?,
        })
    }

    pub(crate) fn source_build_job(&self, attempt: &str, input: BuildSource) -> Result<BuildJob> {
        let conn = self.connection()?;
        let row = fence(&conn, attempt, input.input_revision, true)?;
        crate::operation_trace::validate_build_call(&conn, attempt, input.tool_call_id.as_deref())?;
        if let Some(project) = crate::source_project::ProjectGoal::for_attempt(&row) {
            project.validate()?;
            let files = project.files();
            if files != input.files {
                return Err(Error::invalid(
                    "New workspace source differs from the accepted design",
                ));
            }
            return Ok(BuildJob {
                identity: BuildIdentity::Initial {
                    root_identity: crate::source_project::ProjectGoal::identity(&row["model_uid"]),
                },
                files,
                parameter_diff_base: None,
            });
        }
        let goal = SourceGoal::read(row["goal"].as_str().unwrap())
            .ok_or_else(|| Error::invalid("Source build requires a source edit attempt"))?;
        let base = row["base_preview_id"].as_str().ok_or_else(Error::missing)?;
        let (commit, tree) = verified_tree(self.root(), &conn, base)?
            .ok_or_else(|| Error::invalid("Missing frozen source base"))?;
        if commit != goal.source_commit_id {
            return Err(Error::invalid(
                "Source commit differs from the accepted base",
            ));
        }
        let mut files = BTreeMap::new();
        for (name, bytes) in tree.files {
            if let Some(name) = name.strip_prefix("source/")
                && name != "inventory.json"
            {
                files.insert(
                    name.to_owned(),
                    String::from_utf8(bytes).map_err(|error| Error::internal(error.to_string()))?,
                );
            }
        }
        let identity: Value = conn.query_row(
            "SELECT cad_identity FROM preview_snapshots WHERE preview_id=?1",
            [base],
            |row| crate::store::parse(row.get(0)?),
        )?;
        let parameter_diff_base = if let Some(parameter) = &goal.parameter {
            crate::parameters::verify_source_goal(self.root(), &conn, base, &goal, parameter)?;
            Some(ParameterDiffBase::read(&conn, base, &identity)?)
        } else {
            None
        };
        let changed = if goal.text.is_some() {
            let saved: SourceCheckpoint = serde_json::from_value(row["checkpoint"].clone())
                .map_err(|_| Error::invalid("Source dialogue requires a saved patch checkpoint"))?;
            saved.bind(base, &goal.source_commit_id)?;
            source_scope::validate_checkpoint(&identity, &goal, &files, &saved)?;
            saved.files
        } else {
            let mut changed = BTreeMap::new();
            for edit in goal.edits {
                let path = edit.path();
                let updated = edit.apply(files.get(path).map(String::as_str))?;
                changed.insert(path.to_owned(), updated);
            }
            changed
        };
        if changed != input.files {
            return Err(Error::invalid(
                "Agent workspace edits differ from the accepted patch",
            ));
        }
        files.extend(changed);
        if files.len() > 100 || files.values().map(String::len).sum::<usize>() > MAX_SOURCE_BYTES {
            return Err(Error::invalid(
                "CAD source exceeds the local workflow size limit",
            ));
        }
        Ok(BuildJob {
            identity: BuildIdentity::Existing {
                base_identity: identity,
            },
            files,
            parameter_diff_base,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::unique_fragment;

    #[test]
    fn parameter_patch_cannot_carry_dialogue_or_reference_evidence() {
        use super::*;
        let mut goal = SourceGoal::for_parameter(
            "a".repeat(40),
            SourceEdit::Replace {
                path: "dimensions.py".into(),
                before: "RADIUS_MM = 4.0".into(),
                after: "RADIUS_MM = 4.5".into(),
            },
            ParameterEdit {
                parameter_id: "opening_radius_mm".into(),
                value: 4.5,
            },
        );
        goal.validate().unwrap();
        goal.text = Some("通孔半径改为 1.9 mm".into());
        assert!(goal.validate().is_err());
        goal.text = None;
        goal.message = Some(SourceMessage {
            message_id: 1,
            attachments: vec![],
            clarification: None,
        });
        assert!(goal.validate().is_err());
        goal.message = None;
        goal.edits.clear();
        assert!(goal.validate().is_err());
    }

    #[test]
    fn source_fragment_must_occur_exactly_once_even_if_matches_overlap() {
        assert!(unique_fragment("begin 沉孔 end", "沉孔"));
        assert!(!unique_fragment("沉沉沉", "沉沉"));
        assert!(!unique_fragment("abc", ""));
        assert!(!unique_fragment("abc", "abd"));
    }
}

#[cfg(test)]
mod parameter_diff_base_tests {
    use super::*;
    use crate::snapshot::hash;
    use rusqlite::{Connection, params};
    use serde_json::json;

    fn fixture(parts: Option<Value>, foreign_manifest: bool) -> (Connection, Value) {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch("CREATE TABLE snapshot_artifacts(preview_id TEXT,name TEXT,content BLOB,sha256 TEXT); CREATE TABLE preview_snapshots(preview_id TEXT,manifest_sha256 TEXT);").unwrap();
        let brep = b"bounded synthetic BREP bytes".to_vec();
        let before = json!({"model_uid":"model-a","part_id":"square-washer","preview_id":"base-a","version":"v1","geometry_sha256":hash(&brep)});
        let mut index = json!({"schema":"cad-geometry-index/v1","identity":before,"units":"mm"});
        if let Some(parts) = parts {
            index["parts"] = parts;
        }
        let index = serde_json::to_vec(&index).unwrap();
        let mut manifest = json!({"schema":"cad-sample-snapshot/v1","identity":before,"artifacts":{
            "model.brep":{"sha256":hash(&brep),"bytes":brep.len()},
            "geometry-index.json":{"sha256":hash(&index),"bytes":index.len()}
        }});
        if foreign_manifest {
            manifest["identity"]["preview_id"] = json!("another-base");
        }
        let manifest = serde_json::to_vec(&manifest).unwrap();
        for (name, bytes) in [
            ("model.brep", &brep),
            ("geometry-index.json", &index),
            ("manifest.json", &manifest),
        ] {
            conn.execute(
                "INSERT INTO snapshot_artifacts VALUES ('base',?1,?2,?3)",
                params![name, bytes, hash(bytes)],
            )
            .unwrap();
        }
        conn.execute(
            "INSERT INTO preview_snapshots VALUES ('base',?1)",
            [hash(&manifest)],
        )
        .unwrap();
        (conn, before)
    }

    #[test]
    fn transports_only_the_pinned_brep_and_rejects_hash_or_identity_drift() {
        let (conn, before) = fixture(None, false);
        let base = ParameterDiffBase::read(&conn, "base", &before).unwrap();
        assert_eq!(base.identity, before);
        assert_eq!(
            STANDARD.decode(base.brep_base64).unwrap(),
            b"bounded synthetic BREP bytes"
        );
        assert_eq!(base.brep_sha256, before["geometry_sha256"]);
        conn.execute(
            "UPDATE snapshot_artifacts SET content=x'00' WHERE name='model.brep'",
            [],
        )
        .unwrap();
        assert!(ParameterDiffBase::read(&conn, "base", &before).is_err());
        let (conn, before) = fixture(None, true);
        assert!(ParameterDiffBase::read(&conn, "base", &before).is_err());
    }

    #[test]
    fn never_treats_a_multipart_or_ambiguous_index_as_one_part() {
        for parts in [json!(["plate", "pin"]), json!([]), Value::Null] {
            let (conn, before) = fixture(Some(parts), false);
            assert_eq!(
                ParameterDiffBase::read(&conn, "base", &before)
                    .err()
                    .unwrap()
                    .code,
                "parameter_diff_base"
            );
        }
    }
}
