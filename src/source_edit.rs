//! Bounded source mutations shared by the trusted Agent and the API.
mod observation;
mod picks;
mod scope;

pub(crate) use scope::{EditScope, PartScope};

use crate::{
    contract::{GeometryReference, ParameterEdit},
    snapshot::safe_name,
    source_git::verified_tree,
    store::{Error, Result, Store, fence},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use rusqlite::OptionalExtension;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    ops::Range,
};

pub(crate) const MAX_SOURCE_BYTES: usize = 512 * 1024;
// Each quote requires a uniqueness scan of the same frozen file. At the
// project cap, 64 quotes bound one pass to 32 MiB of source searches.
pub const MAX_REPLACEMENTS: usize = 64;
pub const COMMAND: &str = "edit_cad_source";
pub const WORKFLOW: &str = "cad-source-edit/v1";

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

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Replacement {
    pub before: String,
    pub after: String,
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
    ReplaceMany {
        path: String,
        changes: Vec<Replacement>,
    },
}

struct Located<'a> {
    index: usize,
    original: Range<usize>,
    after: &'a str,
}

impl SourceEdit {
    pub fn path(&self) -> &str {
        match self {
            Self::Create { path, .. }
            | Self::Replace { path, .. }
            | Self::ReplaceMany { path, .. } => path,
        }
    }

    pub(crate) fn fragments(&self) -> Result<Vec<(&str, &str)>> {
        let parts = match self {
            Self::Replace { before, after, .. } => vec![(before.as_str(), after.as_str())],
            Self::ReplaceMany { changes, .. }
                if (2..=MAX_REPLACEMENTS).contains(&changes.len()) =>
            {
                changes
                    .iter()
                    .map(|r| (r.before.as_str(), r.after.as_str()))
                    .collect()
            }
            _ => {
                return Err(Error::invalid(format!(
                    "Use one replacement or a group of 2–{MAX_REPLACEMENTS} replacements"
                )));
            }
        };
        if parts
            .iter()
            .any(|(before, after)| before.is_empty() || before == after)
        {
            return Err(Error::invalid("Source edits must change text"));
        }
        Ok(parts)
    }

    // Find all fragments in the immutable parent before writing any bytes.
    // A preceding replacement can neither supply a missing match nor hide a duplicate.
    fn locate(&self, original: &str) -> Result<Vec<Located<'_>>> {
        let mut edits = Vec::new();
        for (index, (before, after)) in self.fragments()?.into_iter().enumerate() {
            edits.push(Located {
                index,
                original: unique_range(original, before).ok_or_else(conflict)?,
                after,
            });
        }
        edits.sort_unstable_by_key(|e| e.original.start);
        if edits
            .windows(2)
            .any(|pair| pair[0].original.end > pair[1].original.start)
        {
            return Err(conflict());
        }
        Ok(edits)
    }

    /// Byte spans in the resulting draft, in proposal order. A deletion
    /// leaves a zero-width span and cannot authorize a repair of its neighbors.
    pub(crate) fn replacement_ranges(&self, original: &str) -> Result<Vec<Range<usize>>> {
        let edits = self.locate(original)?;
        let mut ranges = vec![0..0; edits.len()];
        let (mut consumed, mut written) = (0, 0);
        for edit in edits {
            let start = written + (edit.original.start - consumed);
            written = start + edit.after.len();
            consumed = edit.original.end;
            ranges[edit.index] = start..written;
        }
        Ok(ranges)
    }

    /// Rebase the live edit grant onto a corrected draft. A quoted fragment may
    /// include immutable context for uniqueness, but its changed bytes must
    /// belong to one surviving replacement. Never widen the grant to the quote.
    pub(crate) fn corrected_ranges(
        &self,
        draft: &str,
        allowed: &[Range<usize>],
    ) -> Result<Vec<Range<usize>>> {
        let mut next = allowed.to_vec();
        for edit in self.locate(draft)? {
            let range = edit.original;
            let owner = allowed
                .iter()
                .position(|span| {
                    let start = range.start.max(span.start);
                    let end = range.end.min(span.end);
                    start < end
                        && edit
                            .after
                            .strip_prefix(&draft[range.start..start])
                            .is_some_and(|rest| rest.ends_with(&draft[end..range.end]))
                })
                .ok_or_else(conflict)?;
            for (index, span) in allowed.iter().enumerate() {
                if index == owner {
                    next[index].end = next[index].end + edit.after.len() - range.len();
                } else if span.start >= allowed[owner].end {
                    next[index].start = next[index].start + edit.after.len() - range.len();
                    next[index].end = next[index].end + edit.after.len() - range.len();
                }
            }
        }
        next.retain(|span| !span.is_empty());
        Ok(next)
    }

    pub fn apply(&self, source: Option<&str>) -> Result<String> {
        match (self, source) {
            (Self::Create { text, .. }, None) => Ok(text.clone()),
            (Self::Replace { .. } | Self::ReplaceMany { .. }, Some(original)) => {
                let edits = self.locate(original)?;
                let mut draft = String::with_capacity(original.len());
                let mut cursor = 0;
                for edit in edits {
                    draft.push_str(&original[cursor..edit.original.start]);
                    draft.push_str(edit.after);
                    cursor = edit.original.end;
                }
                draft.push_str(&original[cursor..]);
                Ok(draft)
            }
            _ => Err(conflict()),
        }
    }
}

fn conflict() -> Error {
    Error::new(
        422,
        "source_edit_conflict",
        "Create needs a new path. Replacements need unique, non-overlapping matches in the original.",
    )
}

fn unique_range(source: &str, fragment: &str) -> Option<Range<usize>> {
    let first = fragment.chars().next()?;
    let start = source.find(fragment)?;
    (!source[start + first.len_utf8()..].contains(fragment))
        .then_some(start..start + fragment.len())
}

pub(crate) fn unique_fragment(source: &str, fragment: &str) -> bool {
    unique_range(source, fragment).is_some()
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

impl SourceEvidence {
    // A frozen drawing can be much larger than the attempt goal. Bind that
    // message row by digest; never copy its polylines or strokes to the goal.
    pub(crate) fn locator(item: &Value) -> Result<Value> {
        let mut source = json!({"kind":item["source"]["kind"]});
        if source["kind"] == "annotation" {
            // Keep the version cross-check, but don't duplicate the user's
            // note or the view. Both are covered by the frozen message hash.
            source["annotation"] = json!({"reference":{
                "preview_id":item["source"]["annotation"]["reference"]["preview_id"]}});
        }
        Ok(json!({"id":item["id"], "preview_id":item["preview_id"],
            "source":source,
            "frozen_sha256":crate::snapshot::hash(&serde_json::to_vec(item)?)}))
    }
}

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct SourceMessage {
    pub message_id: i64,
    pub attachments: Vec<SourceEvidence>,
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
    // Server-resolved ordinal into the immutable checked message, never a part ID supplied by a client.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) target_pick: Option<usize>,
    // Display only. This is not evidence of a geometric change.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) model_intent: Option<String>,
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
            target_pick: None,
            model_intent: None,
        }
    }

    pub fn read(goal: &str) -> Option<Self> {
        serde_json::from_str::<Self>(goal)
            .ok()
            .filter(|goal| goal.command == COMMAND)
    }

    pub fn validate(&self) -> Result<()> {
        if let Some(n) = self.target_pick
            && (!(1..=16).contains(&n)
                || self.parameter.is_some()
                || self.text.is_some()
                || self.edits.len() != 1)
        {
            return Err(unresolved_pick());
        }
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
            Some(text)
                if self.message.is_some()
                    && self.edits.is_empty()
                    && text.len() <= crate::conversation::MAX_TEXT_BYTES =>
            {
                Ok(())
            }
            Some(_) => Err(Error::invalid(
                "Supply source dialogue text up to 32 KiB without patches",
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
        SourceEdit::Create { .. } => Err(Error::invalid("Source edits must change text")),
        _ => edit.fragments().map(|_| ()),
    }
}

/// A bounded source window for the model.
pub fn read_excerpt(file: &str, first: usize, last: usize) -> Result<(String, usize)> {
    if first == 0 || last < first || last - first >= 64 {
        return Err(Error::invalid("ReadSource requires 1–64 lines"));
    }
    let slice = file
        .lines()
        .skip(first - 1)
        .take(last - first + 1)
        .collect::<Vec<_>>();
    let lines = slice.join("\n");
    if slice.is_empty() || lines.len() > 12 * 1024 {
        return Err(Error::invalid(
            "ReadSource window is empty or exceeds 12 KiB",
        ));
    }
    Ok((lines, first - 1 + slice.len()))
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
        || crate::project_dialogue::ProjectDialogue::read(goal).is_some()
}

#[derive(Serialize)]
#[serde(untagged)]
pub(crate) enum BuildIdentity {
    Existing { base_identity: Value },
    Initial { root_identity: Value },
}

struct FrozenSelection<'a> {
    tags: &'a [Value],
    target: Option<usize>,
    approved: Option<EditScope>,
}

#[derive(Serialize)]
pub(crate) struct ParameterDiffBase {
    pub identity: Value,
    pub brep_base64: String,
    pub brep_sha256: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub selected_part: Option<PartScope>,
}

impl ParameterDiffBase {
    pub(crate) fn read(
        conn: &rusqlite::Connection,
        preview: &str,
        identity: &Value,
    ) -> Result<Self> {
        Self::verified(conn, preview, identity, None)
    }

    // Use the server-frozen message both during planning and when the agent
    // submits the patch. Replacing the text goal must not discard the pick.
    pub(crate) fn managed(
        conn: &rusqlite::Connection,
        attempt: &str,
        preview: &str,
        identity: &Value,
    ) -> Result<Self> {
        let (tags, target, context, proposal): (Value, Option<usize>, Value, Value) = conn.query_row(
            "SELECT m.attachments,json_extract(a.goal,'$.target_pick'),i.context,
                    coalesce(json_extract(q.checkpoint,'$.edit_scope'),'null')
             FROM conversation_source_inputs i
             JOIN conversation_messages m ON m.id=i.message_id
             JOIN attempts a ON a.id=i.attempt_id AND a.session_id=m.session_id
             LEFT JOIN attempts q ON q.id=json_extract(i.context,'$.clarification_of')
                    AND q.session_id=a.session_id AND q.base_preview_id=a.base_preview_id
                    AND q.state='completed' AND json_extract(q.checkpoint,'$.provider_tool')='ask'
             WHERE i.attempt_id=?1 AND json_extract(i.context,'$.base_preview_id')=?2
               AND json_extract(i.context,'$.source_commit_id')=json_extract(a.goal,'$.source_commit_id')",
            rusqlite::params![attempt, preview],
            |row| Ok((crate::store::parse(row.get(0)?)?,row.get(1)?,
                crate::store::parse(row.get(2)?)?,crate::store::parse(row.get(3)?)?)),
        )?;
        // A provider cannot add authority to the patch or substitute another pick.
        // The proposal and the matching user answer are independent records.
        if context["approved_scope"] != proposal || (!proposal.is_null() && target.is_some()) {
            return Err(unresolved_pick());
        }
        let approved = serde_json::from_value(proposal).map_err(|_| unresolved_pick())?;
        let tags = tags.as_array().ok_or_else(unresolved_pick)?;
        Self::verified(
            conn,
            preview,
            identity,
            Some(FrozenSelection {
                tags,
                target,
                approved,
            }),
        )
    }

    fn verified(
        conn: &rusqlite::Connection,
        preview: &str,
        identity: &Value,
        selection: Option<FrozenSelection<'_>>,
    ) -> Result<Self> {
        let (brep, index, manifest) = verified_geometry(conn, preview, identity)?;
        let selected_part = if let Some(frozen) = selection {
            let picks = Picks::resolve(preview, &index, &manifest, frozen.tags.iter())?;
            match frozen.approved {
                Some(edit) => Some(picks.approve(edit)?),
                None => picks.target(frozen.target)?,
            }
        } else if index.get("parts").is_some() {
            return Err(invalid_geometry());
        } else {
            None
        };
        Ok(Self {
            selected_part,
            identity: identity.clone(),
            brep_sha256: identity["geometry_sha256"]
                .as_str()
                .ok_or_else(Error::missing)?
                .to_owned(),
            brep_base64: STANDARD.encode(brep),
        })
    }
}

fn invalid_geometry() -> Error {
    Error::new(
        422,
        "parameter_diff_base",
        "Parameter comparison requires the verified base BREP",
    )
}

pub(crate) fn verified_geometry(
    conn: &rusqlite::Connection,
    preview: &str,
    identity: &Value,
) -> Result<(Vec<u8>, Value, Value)> {
    let artifact = |name: &str, limit: usize| -> Result<Vec<u8>> {
        let (bytes, digest): (Vec<u8>, String) = conn
            .query_row(
                "SELECT content,sha256 FROM snapshot_artifacts WHERE preview_id=?1 AND name=?2",
                [preview, name],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()?
            .ok_or_else(invalid_geometry)?;
        if bytes.len() > limit || crate::snapshot::hash(&bytes) != digest {
            return Err(invalid_geometry());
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
        return Err(invalid_geometry());
    }
    let manifest: Value = serde_json::from_slice(&manifest).map_err(|_| invalid_geometry())?;
    let index_value: Value = serde_json::from_slice(&index).map_err(|_| invalid_geometry())?;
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
        || !matches_inventory("model.brep", &brep)
        || !matches_inventory("geometry-index.json", &index)
    {
        return Err(invalid_geometry());
    }
    Ok((brep, index_value, manifest))
}

fn unresolved_pick() -> Error {
    Error::new(
        422,
        "source_pick",
        "标注和所选版本不匹配，请回到原版重新勾选。",
    )
}

#[derive(Serialize, Deserialize)]
pub(crate) struct Pick {
    // Only a directly picked entity can be used for element-to-element distance.
    pub reference: Option<GeometryReference>,
    pub part: Option<String>,
    pub summary: Value,
    pub detail: Value,
}

#[derive(Serialize, Deserialize)]
pub(crate) struct Picks {
    pub items: Vec<Pick>,
    pub owners: Vec<String>,
    parts: Vec<String>,
    inventory: observation::Inventory,
}

impl Picks {
    pub(crate) fn for_message(
        conn: &rusqlite::Connection,
        preview: &str,
        identity: &Value,
        commit: &str,
        tags: &[SourceEvidence],
        frozen: &[Value],
    ) -> Result<Self> {
        if tags.len() != frozen.len() {
            return Err(unresolved_pick());
        }
        for (tag, saved) in tags.iter().zip(frozen) {
            if tag.cad_identity.as_ref() != Some(identity)
                || tag.source_commit_id.as_deref() != Some(commit)
                || tag.attachment != SourceEvidence::locator(saved)?
            {
                return Err(unresolved_pick());
            }
        }
        let (_, index, manifest) = verified_geometry(conn, preview, identity)?;
        Self::resolve(preview, &index, &manifest, frozen.iter())
    }

    pub(crate) fn resolve<'a>(
        preview: &str,
        index: &Value,
        manifest: &Value,
        tags: impl Iterator<Item = &'a Value>,
    ) -> Result<Self> {
        let parts: Vec<String> = if let Some(ids) = index.get("parts") {
            let names: Vec<String> =
                serde_json::from_value(ids.clone()).map_err(|_| invalid_geometry())?;
            let tips = manifest["native"]["parts"]
                .as_array()
                .ok_or_else(invalid_geometry)?;
            if index["identity"]["version"] != crate::source_project::NATIVE_VERSION
                || !(2..=8).contains(&names.len())
                || names.len() != tips.len()
                || names.iter().zip(tips).any(|(id, tip)| tip["tip"] != *id)
            {
                return Err(invalid_geometry());
            }
            names
        } else {
            vec![
                index["identity"]["part_id"]
                    .as_str()
                    .ok_or_else(invalid_geometry)?
                    .to_owned(),
            ]
        };
        Self::from_geometry(preview, index, manifest, tags, parts)
    }

    // Source and data-only imports use the same per-element reference checks.
    // The caller verifies the part inventory against the corresponding archive.
    pub(crate) fn from_geometry<'a>(
        preview: &str,
        index: &Value,
        manifest: &Value,
        tags: impl Iterator<Item = &'a Value>,
        parts: Vec<String>,
    ) -> Result<Self> {
        let mut owners = Vec::new();
        let mut items = Vec::new();
        for (i, tag) in tags.enumerate() {
            let mut pick = resolve_pick(i + 1, tag, preview, index, manifest, &parts)?;
            if let Some(hint) = picks::view_hint(&tag["source"])? {
                pick.detail["view_hint"] = hint;
            }
            if let Some(part) = &pick.part
                && !owners.contains(part)
            {
                owners.push(part.clone());
            }
            items.push(pick);
        }
        Ok(Self {
            items,
            owners,
            inventory: observation::Inventory::new(index, manifest, &parts),
            parts,
        })
    }

    pub(crate) fn multipart(&self) -> bool {
        self.parts.len() > 1
    }

    pub(crate) fn get(&self, number: usize) -> Option<&Pick> {
        self.items.get(number.checked_sub(1)?)
    }

    // Re-resolve at build AND archive. References on other parts never widen write scope.
    pub(crate) fn target(&self, number: Option<usize>) -> Result<Option<PartScope>> {
        if self.owners.len() > 1 {
            let item = number
                .and_then(|n| self.get(n))
                .ok_or_else(unresolved_pick)?;
            return Ok(Some(PartScope::picked(
                &self.parts,
                item.part.clone().ok_or_else(unresolved_pick)?,
            )));
        }
        // Screen hints neither grant an assembly target nor revoke the
        // ordinary single-solid edit that already has a frozen source.
        if number.is_some() {
            return Err(unresolved_pick());
        }
        if !self.multipart() {
            return Ok(None);
        }
        let part_id = self.owners.first().ok_or_else(unresolved_pick)?.clone();
        Ok(Some(PartScope::picked(&self.parts, part_id)))
    }
}

// Resolve IDs solely inside the archived index. Only typed geometry leaves
// the host, never the annotation text, view, raw topology or project paths.
// A part can be selected even without a feature tree. Use the bounds of
// all its indexed faces, never the overall assembly or an adjacent part.
fn part_bounds(index: &Value, part: &str) -> Option<Value> {
    bounds(
        index["faces"]
            .as_array()?
            .iter()
            .filter(|face| face["reference"]["part_id"] == part),
    )
}

fn bounds<'a>(rows: impl Iterator<Item = &'a Value>) -> Option<Value> {
    let mut low = [f64::INFINITY; 3];
    let mut high = [f64::NEG_INFINITY; 3];
    for row in rows {
        let bbox = &row["description"]["bbox_mm"];
        let min = serde_json::from_value::<[f64; 3]>(bbox["min"].clone()).ok()?;
        let max = serde_json::from_value::<[f64; 3]>(bbox["max"].clone()).ok()?;
        for axis in 0..3 {
            if min[axis] > max[axis] {
                return None;
            }
            low[axis] = low[axis].min(min[axis]);
            high[axis] = high[axis].max(max[axis]);
        }
    }
    low[0].is_finite().then(|| json!({"min":low,"max":high}))
}

fn resolve_pick(
    n: usize,
    tag: &Value,
    preview: &str,
    index: &Value,
    manifest: &Value,
    parts: &[String],
) -> Result<Pick> {
    if tag["preview_id"] != preview {
        return Err(unresolved_pick());
    }
    let source = &tag["source"];
    match source["kind"].as_str() {
        Some("edge_loop") => return picks::edge_loop(n, &source["ring"], index, parts),
        Some("section_contour") => return picks::contour(n, source, index, parts),
        Some("view_ink") => return picks::ink(n, source, preview, index, manifest),
        Some("annotation") => {}
        _ => return Err(unresolved_pick()),
    }
    let reference = &source["annotation"]["reference"];
    if reference["preview_id"] != preview {
        return Err(unresolved_pick());
    }
    let entity = reference["entity_id"]
        .as_str()
        .ok_or_else(unresolved_pick)?;
    let kind = reference["kind"].as_str().ok_or_else(unresolved_pick)?;
    let (part, element) = match kind {
        "part" => (entity, None),
        "face" | "edge" => {
            let (owner, id) = entity.split_once('/').ok_or_else(unresolved_pick)?;
            (owner, Some(id))
        }
        _ => return Err(unresolved_pick()),
    };
    let pos = parts
        .iter()
        .position(|p| p == part)
        .ok_or_else(unresolved_pick)?;
    let mut summary = json!({"pick":n, "part":part, "kind":kind});
    let mut detail = json!({"pick":n,"part":part,"kind":kind});
    if let Some(id) = element {
        let collection = if kind == "face" { "faces" } else { "edges" };
        let row = index[collection]
            .as_array()
            .and_then(|rows| rows.iter().find(|r| r["element_id"] == id))
            .ok_or_else(unresolved_pick)?;
        let bound = &row["reference"];
        if bound["part_id"] != part
            || bound["kind"] != kind
            || bound["element_id"] != id
            || bound["preview_id"] != index["identity"]["preview_id"]
        {
            return Err(unresolved_pick());
        }
        let d = &row["description"];
        summary["element"] = json!(id);
        if let Some(t) = d["geometry_type"]
            .as_str()
            .filter(|s| s.len() <= 32 && s.bytes().all(|c| c.is_ascii_uppercase() || c == b'_'))
        {
            summary["geometry"] = json!(t);
        }
        let vector = |v: &Value| serde_json::from_value::<[f64; 3]>(v.clone()).ok();
        if let Some(center) = vector(&d["centre_mm"]) {
            summary["center_mm"] = json!(center);
        }
        for key in ["normal_xyz", "tangent_xyz", "midpoint_mm"] {
            if let Some(v) = vector(&d[key]) {
                detail[key] = json!(v);
            }
        }
        if let (Some(min), Some(max)) = (vector(&d["bbox_mm"]["min"]), vector(&d["bbox_mm"]["max"]))
        {
            detail["bbox_mm"] = json!({"min":min,"max":max});
        }
        for key in ["area_mm2", "length_mm"] {
            if let Some(value) = d[key].as_f64() {
                detail[key] = json!(value);
            }
        }
        // Only the archived analytic support can give a diameter. The centroid
        // in the pick summary need not lie on the axis of a trimmed surface.
        let a = &row["analytic"];
        if let (Some(diameter), Some(axis)) = (a["diameter_mm"].as_f64(), vector(&a["axis_xyz"]))
            && diameter > 0.0
        {
            if kind == "edge"
                && d["geometry_type"] == "CIRCLE"
                && let (Some(center), Some(closed), Some(sweep)) = (
                    vector(&a["circle_center_mm"]),
                    a["closed"].as_bool(),
                    a["sweep_deg"].as_f64(),
                )
                && sweep > 0.0
            {
                detail["diameter_mm"] = json!(diameter);
                detail["axis_xyz"] = json!(axis);
                detail["circle_center_mm"] = json!(center);
                detail["closed"] = json!(closed);
                detail["sweep_deg"] = json!(sweep);
            } else if kind == "face"
                && d["geometry_type"] == "CYLINDER"
                && let Some(point) = vector(&a["axis_point_mm"])
            {
                detail["diameter_mm"] = json!(diameter);
                detail["axis_xyz"] = json!(axis);
                detail["axis_point_mm"] = json!(point);
            }
        }
        // A known native driver is optional evidence, never a gate or a prescribed edit.
        let bore = &row["native_bore"];
        if let (Some(key), Some(r)) = (bore["property"].as_str(), bore["radius_mm"].as_f64())
            && key.len() <= 96
            && key.ends_with(".Radius")
            && r > 0.0
            && manifest["parameters"][key].as_f64() == Some(r)
        {
            detail["lengths_mm"] = json!({(key):r});
        }
    } else if let Some(bounds) = part_bounds(index, part) {
        detail["bbox_mm"] = bounds;
    }
    let tip = if parts.len() > 1 {
        &manifest["native"]["parts"][pos]
    } else {
        &manifest["native"]
    };
    if let Some(name) = tip["tip"].as_str().filter(|s| s.len() <= 96) {
        detail["final_object"] = json!(name);
    }
    if parts.len() > 1 {
        if let Ok(center) = serde_json::from_value::<[f64; 3]>(tip["center_mm"].clone()) {
            detail["part_center_mm"] = json!(center);
        }
        if let Some(volume) = tip["volume_mm3"].as_f64() {
            detail["part_volume_mm3"] = json!(volume);
        }
    } else if let Some(volume) = manifest["volume_mm3"].as_f64() {
        detail["part_volume_mm3"] = json!(volume);
    }
    // The final object's driver is a part hint, not a claim about the picked face.
    if let Some(driver) = tip["driver"].as_str().filter(|s| s.len() <= 96)
        && let Some(value) = manifest["parameters"][driver].as_f64()
    {
        detail["part_length_mm"] = json!({(driver):value});
    }
    Ok(Pick {
        reference: Some(serde_json::from_value(reference.clone()).map_err(|_| unresolved_pick())?),
        part: Some(part.into()),
        summary,
        detail,
    })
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
    pub(crate) fn source_build_job(&self, attempt: &str, input: BuildSource) -> Result<BuildJob> {
        let conn = self.connection()?;
        let row = fence(&conn, attempt, input.input_revision, true)?;
        crate::operation_trace::validate_build_call(&conn, attempt, input.tool_call_id.as_deref())?;
        if let Some(root) = crate::source_project::ManagedRoot::for_attempt(&row) {
            if !crate::provider::source::authorized(&conn, attempt, &row) {
                return Err(Error::missing());
            }
            let root_identity = root.identity(&row["model_uid"]);
            let files = root.files();
            if files != input.files {
                return Err(Error::invalid(
                    "New workspace source differs from the accepted design",
                ));
            }
            return Ok(BuildJob {
                identity: BuildIdentity::Initial { root_identity },
                files,
                parameter_diff_base: None,
            });
        }
        let goal = SourceGoal::read(row["goal"].as_str().unwrap())
            .ok_or_else(|| Error::invalid("Source build requires a source edit attempt"))?;
        goal.validate()?;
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
        } else if crate::provider::source::authorized(&conn, attempt, &row) {
            Some(ParameterDiffBase::managed(&conn, attempt, base, &identity)?)
        } else {
            return Err(Error::missing());
        };
        if goal.text.is_some() || goal.edits.is_empty() {
            return Err(Error::invalid("Missing accepted source patch"));
        }
        let changed = {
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
        });
        assert!(goal.validate().is_err());
        goal.message = None;
        goal.edits.clear();
        assert!(goal.validate().is_err());
    }

    #[test]
    fn atomic_replacements_use_one_original_and_report_draft_bytes_in_request_order() {
        use super::{Replacement, SourceEdit};
        let group = |pairs: &[(&str, &str)]| SourceEdit::ReplaceMany {
            path: "model.py".into(),
            changes: pairs
                .iter()
                .map(|&(before, after)| Replacement {
                    before: before.into(),
                    after: after.into(),
                })
                .collect(),
        };
        let source = "甲=1;乙=2;丙=3";
        let edit = group(&[("丙=3", "C"), ("甲", "甲板"), ("乙=2;", "")]);
        assert_eq!(edit.apply(Some(source)).unwrap(), "甲板=1;C");
        assert_eq!(
            edit.replacement_ranges(source).unwrap(),
            [9..10, 0..6, 9..9]
        );
        let reversed = group(&[("乙=2;", ""), ("甲", "甲板"), ("丙=3", "C")]);
        assert_eq!(reversed.apply(Some(source)).unwrap(), "甲板=1;C");
        assert!(
            group(&[("甲=1", "x"), ("1;乙", "y")])
                .apply(Some(source))
                .is_err()
        );
        assert!(
            group(&[("甲", "新增"), ("新增", "x")])
                .apply(Some(source))
                .is_err()
        );
        assert!(group(&[("甲", "x")]).apply(Some(source)).is_err());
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
