//! Version-bound parameter declarations for the installed public CAD producer.
use crate::{
    contract::*,
    snapshot::{ValidatedSnapshot, hash},
    store::{Error, Result, parse},
};
use rusqlite::{Connection, OptionalExtension};
use serde_json::{Value, json};
use std::sync::LazyLock;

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

pub(crate) fn declaration(conn: &Connection, preview: &str) -> Result<Value> {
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
    Ok(
        json!({"preview_id": preview, "profile": profile, "parameters": entries.into_iter().collect::<Vec<_>>() }),
    )
}

pub(crate) fn value_for_edit(conn: &Connection, base: &str, edit: ParameterEdit) -> Result<f64> {
    let current = declared_value(conn, base)?.ok_or_else(|| {
        Error::new(
            422,
            "parameters_unsupported",
            "The base preview does not declare an editable parameter profile",
        )
    })?;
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
