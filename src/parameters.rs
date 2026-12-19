//! Version-bound parameter declarations for fixed and Python source producers.
use crate::{
    contract::*,
    snapshot::{ValidatedSnapshot, hash},
    source_edit::SourceGoal,
    source_parameters,
    store::{Error, Result, parse},
};
use rusqlite::{Connection, OptionalExtension};
use serde_json::{Value, json};
use std::{path::Path, sync::LazyLock};

mod receipt;
pub(crate) use receipt::{acceptance, submit};

static BUNDLED_B_MANIFEST: LazyLock<String> = LazyLock::new(|| {
    hash(include_bytes!(
        "../artifacts/cad-sample/b-counterbore/manifest.json"
    ))
});

fn is_fan_seat_b(identity: &Value) -> bool {
    identity["model_uid"] == "fan-seat-sample"
        && identity["part_id"] == "fan-seat"
        && identity["version"] == "b-counterbore"
}

pub(crate) fn declared_value(conn: &Connection, preview: &str) -> Result<Option<f64>> {
    let row = conn
        .query_row(
            "SELECT s.manifest_sha256, s.cad_identity, p.parameters, a.goal
         FROM preview_snapshots s JOIN previews p ON p.id=s.preview_id
         JOIN attempts a ON a.id=p.attempt_id WHERE p.id=?1",
            [preview],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    parse(row.get(1)?)?,
                    parse(row.get(2)?)?,
                    row.get::<_, String>(3)?,
                ))
            },
        )
        .optional()?;
    let Some((digest, identity, parameters, goal)) = row else {
        return Ok(None);
    };
    if !is_fan_seat_b(&identity) {
        return Ok(None);
    }
    if digest == *BUNDLED_B_MANIFEST {
        // The producer profile registers the exact pre-profile archive shipped in the repo.
        return Ok(parameters["recess_depth"]
            .as_f64()
            .and_then(manual_recess_value));
    }
    // Subsequent versions inherit the profile through the validated manual edit receipt.
    Ok(ManualRecessGoal::read(&goal)
        .and_then(|goal| manual_recess_value(goal.depth_mm))
        .filter(|value| parameters["edited_recess_depth_mm"].as_f64() == Some(*value)))
}

pub(crate) fn declaration(root: &Path, conn: &Connection, preview: &str) -> Result<Value> {
    let exists = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM previews WHERE id=?1)",
        [preview],
        |row| row.get::<_, bool>(0),
    )?;
    if !exists {
        return Err(Error::missing());
    }
    let entries = declared_value(conn, preview)?.map(|value| {
        json!({
            "id": RECESS_PARAMETER_ID, "type": "number", "unit": "mm", "value": value,
            "minimum": RECESS_PARAMETER_MIN, "maximum": RECESS_PARAMETER_MAX,
            "step": RECESS_PARAMETER_STEP,
        })
    });
    let profile = entries.as_ref().map(|_| RECESS_PARAMETER_PROFILE);
    if profile.is_none()
        && let Some(source) = source_parameters::read(root, conn, preview)?
    {
        return Ok(
            json!({"preview_id": preview, "profile": source_parameters::PROFILE,
            "parameters": source.entries()}),
        );
    }
    Ok(
        json!({"preview_id": preview, "profile": profile, "parameters": entries.into_iter().collect::<Vec<_>>() }),
    )
}

fn fixed_value(current: f64, edit: ParameterEdit) -> Result<f64> {
    let value = manual_recess_value(edit.value)
        .filter(|_| edit.parameter_id == RECESS_PARAMETER_ID)
        .ok_or_else(|| {
            Error::new(
                422,
                "invalid_parameter",
                "Supply recess_depth_mm between 0.10 and 5.90 mm in 0.01 mm increments",
            )
        })?;
    if current == value {
        return Err(Error::new(
            422,
            "parameter_unchanged",
            "The value is already present in the base preview",
        ));
    }
    Ok(value)
}

pub(crate) fn attempt(
    root: &Path,
    conn: &Connection,
    revision: i64,
    base: &str,
    edit: ParameterEdit,
) -> Result<StartAttempt> {
    let goal = if let Some(current) = declared_value(conn, base)? {
        serde_json::to_string(&ManualRecessGoal {
            command: MANUAL_RECESS_COMMAND.into(),
            depth_mm: fixed_value(current, edit)?,
        })?
    } else if let Some(profile) = source_parameters::read(root, conn, base)? {
        serde_json::to_string(&profile.edit(edit)?)?
    } else {
        return Err(unsupported());
    };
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
    if let Some(goal) = ManualRecessGoal::read(goal) {
        return Some(ParameterEdit {
            parameter_id: RECESS_PARAMETER_ID.into(),
            value: goal.depth_mm,
        });
    }
    SourceGoal::read(goal)?.parameter
}

pub(crate) fn validate_result(
    conn: &Connection,
    attempt: &Value,
    snapshot: &ValidatedSnapshot,
    complete: bool,
) -> Result<()> {
    let Some(goal) = ManualRecessGoal::read(attempt["goal"].as_str().unwrap()) else {
        return Ok(());
    };
    let base = attempt["base_preview_id"].as_str();
    let base_is_declared = if let Some(base) = base {
        declared_value(conn, base)?.is_some()
    } else {
        false
    };
    if !complete
        || !is_fan_seat_b(&snapshot.identity)
        || !base_is_declared
        || manual_recess_value(goal.depth_mm) != Some(goal.depth_mm)
        || snapshot.parameters["edited_recess_depth_mm"].as_f64() != Some(goal.depth_mm)
    {
        return Err(Error::new(
            422,
            "parameter_snapshot_mismatch",
            "Parameter candidate must complete the requested value against its declared CAD base",
        ));
    }
    Ok(())
}
