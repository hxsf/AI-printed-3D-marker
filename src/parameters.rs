//! Version-bound parameter declarations for archived Python source.
use crate::{
    contract::*,
    source_edit::SourceGoal,
    source_parameters,
    store::{Error, Result},
};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::path::Path;

mod receipt;
pub(crate) use receipt::{acceptance, submit};

pub(crate) fn declaration(root: &Path, conn: &Connection, preview: &str) -> Result<Value> {
    let exists = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM previews WHERE id=?1)",
        [preview],
        |row| row.get::<_, bool>(0),
    )?;
    if !exists {
        return Err(Error::missing());
    }
    let profile = source_parameters::read(root, conn, preview)?;
    Ok(
        json!({"preview_id": preview,"profile": profile.as_ref().map(|_|source_parameters::PROFILE),
        "parameters": profile.map(|p| p.entries()).unwrap_or_default()}),
    )
}

pub(crate) fn attempt(
    root: &Path,
    conn: &Connection,
    revision: i64,
    base: &str,
    edit: ParameterEdit,
) -> Result<StartAttempt> {
    let profile = source_parameters::read(root, conn, base)?.ok_or_else(unsupported)?;
    let goal = serde_json::to_string(&profile.edit(edit)?)?;
    Ok(StartAttempt {
        expected_input_revision: revision,
        base_preview_id: Some(base.into()),
        goal,
    })
}

fn unsupported() -> Error {
    Error::new(
        422,
        "parameters_unsupported",
        "The base preview does not declare an editable parameter profile",
    )
}

pub(crate) fn verify_source_goal(
    root: &Path,
    conn: &Connection,
    base: &str,
    goal: &SourceGoal,
    parameter: &ParameterEdit,
) -> Result<()> {
    let profile = source_parameters::read(root, conn, base)?.ok_or_else(unsupported)?;
    if goal.edits != profile.edit(parameter.clone())?.edits {
        return Err(Error::invalid(
            "Source parameter patch does not match the declared binding",
        ));
    }
    Ok(())
}

pub(crate) fn target(goal: &str) -> Option<ParameterEdit> {
    SourceGoal::read(goal)?.parameter
}
