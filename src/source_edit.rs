//! Bounded source mutations shared by the trusted Agent and the API.
use crate::{
    contract::StartAttempt,
    snapshot::safe_name,
    source_checkpoint::{MAX_SOURCE_BYTES, SourceCheckpoint},
    source_git::{source_commit, verified_tree},
    store::{Error, Result, Store, fence},
};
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

fn unique_fragment(source: &str, fragment: &str) -> bool {
    let Some(first_character) = fragment.chars().next() else {
        return false;
    };
    source
        .find(fragment)
        .is_some_and(|start| !source[start + first_character.len_utf8()..].contains(fragment))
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
}

impl SourceGoal {
    pub fn read(goal: &str) -> Option<Self> {
        serde_json::from_str::<Self>(goal)
            .ok()
            .filter(|goal| goal.command == COMMAND)
    }

    pub fn validate(&self) -> Result<()> {
        match self.text.as_deref() {
            Some(text) if self.edits.is_empty() && text.len() <= 2_048 => Ok(()),
            Some(_) => Err(Error::invalid(
                "Supply source dialogue text up to 2 KiB without patches",
            )),
            None => validate_edits(&self.edits),
        }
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
}

#[derive(Serialize)]
pub(crate) struct BuildJob {
    pub base_identity: Value,
    pub files: BTreeMap<String, String>,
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
        let changed = if goal.text.is_some() {
            let saved: SourceCheckpoint = serde_json::from_value(row["checkpoint"].clone())
                .map_err(|_| Error::invalid("Source dialogue requires a saved patch checkpoint"))?;
            saved.bind(base, &goal.source_commit_id)?;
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
        let identity: String = conn.query_row(
            "SELECT cad_identity FROM preview_snapshots WHERE preview_id=?1",
            [base],
            |row| row.get(0),
        )?;
        Ok(BuildJob {
            base_identity: serde_json::from_str(&identity)?,
            files,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::unique_fragment;

    #[test]
    fn source_fragment_must_occur_exactly_once_even_if_matches_overlap() {
        assert!(unique_fragment("begin 沉孔 end", "沉孔"));
        assert!(!unique_fragment("沉沉沉", "沉沉"));
        assert!(!unique_fragment("abc", ""));
        assert!(!unique_fragment("abc", "abd"));
    }
}
