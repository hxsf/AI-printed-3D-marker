//! First-part projects from frozen model source or an installed dimensioned recipe.
use crate::store::{Error, Result};
use serde::{Deserialize, Deserializer, Serialize, Serializer, de};
use serde_json::{Value, json, value::RawValue};
use std::{collections::BTreeMap, fmt};

pub(crate) mod drilling;
use drilling::Hole;

const COMMAND: &str = "create_cad_source_project";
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
    ManagedRoot::for_attempt(row)
        .map(ManagedRoot::files)
        .or_else(|| ProjectGoal::for_attempt(row).map(|project| project.files()))
}

const PART: &str = "square-washer";
const VARIANT: &str = "v1";
// Version of the installed source declaration, independent of CAD identity
// and the public, resolved parameter list. Only the API can freeze this.
pub const WASHER_PROFILE: &str = "cad-source-parameters/v2";

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ProjectGoal {
    command: String,
    side_mm: Millimetres,
    hole_diameter_mm: Millimetres,
    thickness_mm: Millimetres,
    // Keep the original declaration byte-for-byte on old diameter-only archives.
    #[serde(skip_deserializing, skip_serializing_if = "std::ops::Not::not")]
    diameter_only: bool,
    #[serde(skip_deserializing, skip_serializing_if = "Option::is_none")]
    parameter_schema: Option<&'static str>,
    #[serde(skip_deserializing, skip_serializing_if = "Vec::is_empty")]
    pub(crate) through_holes_mm: Vec<Hole>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ProjectDimensions {
    side_mm: Box<RawValue>,
    hole_diameter_mm: Box<RawValue>,
    thickness_mm: Box<RawValue>,
}

#[derive(Clone, Copy)]
struct Millimetres(u16);

impl Millimetres {
    fn parse(value: &str) -> Option<Self> {
        // Keep the integer text format's optional leading plus sign.
        let value = value.strip_prefix('+').unwrap_or(value);
        let (whole, hundredths) = match value.split_once('.') {
            Some((whole, fraction)) => {
                let place = match fraction.as_bytes() {
                    [a] if a.is_ascii_digit() => 10,
                    [a, b] if a.is_ascii_digit() && b.is_ascii_digit() => 1,
                    _ => return None,
                };
                (whole, fraction.parse::<u16>().ok()? * place)
            }
            None => (value, 0),
        };
        if whole.is_empty() || !whole.bytes().all(|digit| digit.is_ascii_digit()) {
            return None;
        }
        let whole = whole.parse::<u16>().ok()?;
        Some(Self(whole.checked_mul(100)?.checked_add(hundredths)?))
    }
}

impl fmt::Display for Millimetres {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let whole = self.0 / 100;
        match self.0 % 100 {
            0 => write!(f, "{whole}"),
            fraction if fraction % 10 == 0 => write!(f, "{whole}.{}", fraction / 10),
            fraction => write!(f, "{whole}.{fraction:02}"),
        }
    }
}

impl<'de> Deserialize<'de> for Millimetres {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> std::result::Result<Self, D::Error> {
        let raw = Box::<RawValue>::deserialize(deserializer)?;
        Self::parse(raw.get()).ok_or_else(|| de::Error::custom("Invalid millimetre value"))
    }
}

impl Serialize for Millimetres {
    fn serialize<S: Serializer>(&self, serializer: S) -> std::result::Result<S::Ok, S::Error> {
        if self.0.is_multiple_of(100) {
            // Integer dimensions retain their representation in goals and source modules.
            serializer.serialize_u16(self.0 / 100)
        } else {
            serializer.serialize_f64(f64::from(self.0) / 100.0)
        }
    }
}

impl ProjectDimensions {
    // Responses' number schema permits zero padding. Keep the local decision
    // protocol and stored goals strict, and never round a nonzero decimal.
    pub(crate) fn trim_fractional_zeros(&mut self) -> serde_json::Result<()> {
        for token in [
            &mut self.side_mm,
            &mut self.hole_diameter_mm,
            &mut self.thickness_mm,
        ] {
            let number = trim_padding(token.get());
            if number.len() < token.get().len() {
                *token = RawValue::from_string(number.to_owned())?;
            }
        }
        Ok(())
    }

    pub(crate) fn goal(&self) -> Result<ProjectGoal> {
        ProjectGoal::dimensions(
            self.side_mm.get(),
            self.hole_diameter_mm.get(),
            self.thickness_mm.get(),
        )
    }

    pub(crate) fn worker_goal(&self) -> Result<ProjectGoal> {
        let mut project = self.goal()?;
        project.parameter_schema = Some(WASHER_PROFILE);
        Ok(project)
    }
}

fn trim_padding(raw: &str) -> &str {
    if let Some((_, fraction)) = raw.split_once('.')
        && fraction.len() > 2
        && fraction.bytes().all(|b| b.is_ascii_digit())
    {
        return raw.trim_end_matches('0').trim_end_matches('.');
    }
    raw
}

pub(crate) fn provider_mm(raw: &str) -> Option<f64> {
    Millimetres::parse(trim_padding(raw)).map(|mm| f64::from(mm.0) / 100.0)
}

impl ProjectGoal {
    pub(crate) fn reserved(goal: &str) -> bool {
        serde_json::from_str::<Value>(goal).is_ok_and(|value| value["command"] == COMMAND)
    }

    fn dimensions(side: &str, diameter: &str, thickness: &str) -> Result<Self> {
        let number = |value| Millimetres::parse(value).ok_or_else(Self::invalid_dimensions);
        let goal = Self {
            command: COMMAND.into(),
            diameter_only: false,
            parameter_schema: None,
            through_holes_mm: Vec::new(),
            side_mm: number(side)?,
            hole_diameter_mm: number(diameter)?,
            thickness_mm: number(thickness)?,
        };
        goal.validate()?;
        Ok(goal)
    }

    fn invalid_dimensions() -> Error {
        Error::new(
            422,
            "source_project_dimensions",
            "Use plain decimal millimetres with at most two fractional digits. Side 10–200 mm, thickness 1–30 mm and hole diameter 2 mm to side minus 4 mm.",
        )
    }

    pub fn read(goal: &str) -> Option<Self> {
        serde_json::from_str::<Self>(goal)
            .ok()
            .filter(|goal| goal.command == COMMAND)
    }

    // The marker is metadata on an accepted Worker job, never on a model
    // decision. An unmarked checkpoint retains its exact two-parameter recipe.
    pub(crate) fn read_frozen_initial(mut frozen: Value) -> Option<Self> {
        let schema = match frozen.as_object_mut()?.remove("parameter_schema") {
            None => None,
            Some(Value::String(schema)) if schema == WASHER_PROFILE => Some(WASHER_PROFILE),
            _ => return None,
        };
        let mut project = Self::read(&frozen.to_string())?;
        project.parameter_schema = schema;
        Some(project)
    }

    // Only an edit job may carry the original diameter-only declaration.
    pub fn read_frozen_parent(mut parent: Value) -> Option<Self> {
        if let Some(holes) = parent.as_object_mut()?.remove("through_holes_mm") {
            let mut project = Self::read_frozen_initial(parent)?;
            if project.parameter_schema != Some(WASHER_PROFILE) {
                return None;
            }
            project.through_holes_mm = serde_json::from_value(holes).ok()?;
            project.validate().ok()?;
            return Some(project);
        }
        match parent.as_object_mut()?.remove("diameter_only") {
            None => Self::read_frozen_initial(parent),
            Some(Value::Bool(true)) => {
                let mut project = Self::read(&parent.to_string())?;
                project.diameter_only = true;
                Some(project)
            }
            _ => None,
        }
    }

    pub fn validate(&self) -> Result<()> {
        if !(1000..=20000).contains(&self.side_mm.0)
            || !(200..=self.side_mm.0 - 400).contains(&self.hole_diameter_mm.0)
            || !(100..=3000).contains(&self.thickness_mm.0)
        {
            return Err(Self::invalid_dimensions());
        }
        self.check_holes()
    }

    pub(crate) fn from_parameters(mut values: Value) -> Option<Self> {
        let holes = values.as_object_mut()?.remove("through_holes_mm");
        if values.as_object_mut()?.remove("units")? != "mm" || values.as_object()?.len() != 3 {
            return None;
        }
        values["command"] = json!(COMMAND);
        let mut project = Self::read(&values.to_string())?;
        if let Some(holes) = holes {
            project.through_holes_mm = serde_json::from_value(holes).ok()?;
        }
        project.validate().ok()?;
        Some(project)
    }

    // Only call with a verified Git/archive tree. The verified inventory also
    // accounts for non-Python assets that aren't projected into Git.
    pub(crate) fn frozen_washer(files: &BTreeMap<String, Vec<u8>>) -> Option<Self> {
        let project =
            Self::from_parameters(serde_json::from_slice(files.get("parameters.json")?).ok()?)?
                .with_declaration(files.get("source/editable_parameters.py")?)?;
        let inventory: Value = serde_json::from_slice(files.get("source/inventory.json")?).ok()?;
        let inventory = inventory.as_object()?;
        let expected = project.files();
        if inventory.len() != expected.len()
            || expected.iter().any(|(name, data)| {
                !inventory.contains_key(name)
                    || files.get(&format!("source/{name}")).map(Vec::as_slice)
                        != Some(data.as_bytes())
            })
        {
            return None;
        }
        Some(project)
    }

    pub(crate) fn hole_diameter(&self) -> f64 {
        f64::from(self.hole_diameter_mm.0) / 100.0
    }

    // Compute bounds in hundredths before converting to display values.
    pub(crate) fn side_minimum_and_hole_maximum(&self) -> (f64, f64) {
        (
            f64::from((self.hole_diameter_mm.0 + 400).max(1000)) / 100.0,
            f64::from(self.side_mm.0 - 400) / 100.0,
        )
    }

    pub(crate) fn with_declaration(mut self, bytes: &[u8]) -> Option<Self> {
        // Match the complete declaration, never infer permissions from the
        // presence of SIDE_MM (which all historical models already contain).
        for (diameter_only, schema) in [(false, Some(WASHER_PROFILE)), (false, None), (true, None)]
        {
            self.diameter_only = diameter_only;
            self.parameter_schema = schema;
            if (self.through_holes_mm.is_empty() || schema.is_some())
                && bytes == self.declaration().as_bytes()
            {
                return Some(self);
            }
        }
        None
    }

    // The message has already named the diameter and supplied an explicit unit.
    // Reject signed offsets and validate the absolute value before conversion.
    pub(crate) fn hole_edit(&self, mm: &str) -> Option<crate::contract::ParameterEdit> {
        if mm.starts_with('+') {
            return None;
        }
        let hole = Millimetres::parse(mm)?;
        Self {
            hole_diameter_mm: hole,
            ..self.clone()
        }
        .validate()
        .ok()?;
        Some(crate::contract::ParameterEdit {
            parameter_id: "hole_diameter_mm".into(),
            value: f64::from(hole.0) / 100.0,
        })
    }

    // The socketless producer only executes installed code. The typed patch
    // must yield exactly the source of another valid fixed washer.
    pub fn patched_parameter(&self, goal: &crate::source_edit::SourceGoal) -> Result<Self> {
        goal.validate()?;
        let parameter = goal
            .parameter
            .as_ref()
            .ok_or_else(Self::invalid_dimensions)?;
        let value = Millimetres::parse(&parameter.value.to_string())
            .ok_or_else(Self::invalid_dimensions)?;
        let mut next = self.clone();
        match parameter.parameter_id.as_str() {
            "hole_diameter_mm" => next.hole_diameter_mm = value,
            "thickness_mm" if !self.diameter_only => next.thickness_mm = value,
            "side_mm" if self.parameter_schema == Some(WASHER_PROFILE) => next.side_mm = value,
            _ => return Err(Self::invalid_dimensions()),
        }
        next.validate()?;
        let mut files = self.files();
        let edit = &goal.edits[0];
        let changed = edit.apply(files.get(edit.path()).map(String::as_str))?;
        files.insert(edit.path().into(), changed);
        if files != next.files() {
            return Err(Self::invalid_dimensions());
        }
        Ok(next)
    }

    fn declaration(&self) -> String {
        // v2 declares static outer limits. Profile::from_verified intersects
        // them with the other dimension on every read, so one edit changes
        // exactly one literal without rewriting the declaration or model.
        let hole_limit = if self.parameter_schema.is_some() {
            Millimetres(19600)
        } else {
            Millimetres(self.side_mm.0.saturating_sub(400))
        };
        let mut declaration = json!({
            "schema": self.parameter_schema.unwrap_or(crate::source_parameters::PROFILE),
            "parameters": [{
                "id": "hole_diameter_mm", "unit": "mm",
                "minimum": 2, "maximum": hole_limit,
                "step": 0.01,
                "source": {"path": "dimensions.py", "symbol": "HOLE_DIAMETER_MM"},
            }],
        });
        if !self.diameter_only {
            declaration["parameters"]
                .as_array_mut()
                .unwrap()
                .push(json!({
                    "id": "thickness_mm", "unit": "mm",
                    "minimum": 1, "maximum": 30, "step": 0.01,
                    "source": {"path": "dimensions.py", "symbol": "THICKNESS_MM"},
                }));
        }
        if self.parameter_schema.is_some() {
            declaration["parameters"]
                .as_array_mut()
                .unwrap()
                .push(json!({
                    "id": "side_mm", "unit": "mm",
                    "minimum": 10, "maximum": 200, "step": 0.01,
                    "source": {"path": "dimensions.py", "symbol": "SIDE_MM"},
                }));
        }
        format!("r\"\"\"\n{declaration}\n\"\"\"\n")
    }

    pub fn files(&self) -> BTreeMap<String, String> {
        let mut files: BTreeMap<String, String> = BTreeMap::from([
            (
                "dimensions.py".into(),
                format!(
                    "SIDE_MM = {}\nHOLE_DIAMETER_MM = {}\nTHICKNESS_MM = {}\n",
                    self.side_mm, self.hole_diameter_mm, self.thickness_mm,
                ),
            ),
            ("editable_parameters.py".into(), self.declaration()),
            (
                ENTRYPOINT.into(),
                r#"import cadquery as cq

from .dimensions import SIDE_MM, HOLE_DIAMETER_MM, THICKNESS_MM

PARAMETERS = {
    "side_mm": SIDE_MM,
    "hole_diameter_mm": HOLE_DIAMETER_MM,
    "thickness_mm": THICKNESS_MM,
}

def make_model(_variant):
    p = PARAMETERS
    return (cq.Workplane("XY")
            .box(p["side_mm"], p["side_mm"], p["thickness_mm"], centered=(True, True, False))
            .faces(">Z").workplane().hole(p["hole_diameter_mm"]).val())
"#
                .into(),
            ),
        ]);
        if !self.through_holes_mm.is_empty() {
            files.insert(ENTRYPOINT.into(), self.model_source(&files[ENTRYPOINT]));
        }
        files
    }

    pub(crate) fn identity(model_uid: &Value) -> Value {
        json!({"model_uid": model_uid, "part_id": PART, "version": VARIANT})
    }

    pub(crate) fn verify_result(
        &self,
        model_uid: &Value,
        snapshot: &crate::snapshot::ValidatedSnapshot,
    ) -> Result<()> {
        let expected = Self::identity(model_uid);
        let mut parameters = json!({"side_mm": self.side_mm, "hole_diameter_mm": self.hole_diameter_mm, "thickness_mm": self.thickness_mm, "units": "mm"});
        if !self.through_holes_mm.is_empty() {
            parameters["through_holes_mm"] = json!(self.through_holes_mm);
        }
        if expected
            .as_object()
            .unwrap()
            .iter()
            .any(|(key, value)| snapshot.identity[key] != *value)
            || snapshot.parameters != parameters
        {
            return Err(Error::new(
                422,
                "snapshot_mismatch",
                "Root CAD identity and dimensions must match the accepted design",
            ));
        }
        if snapshot.manifest["meshing"]
            != json!({"linear_deflection_mm": 0.05, "angular_deflection_radians": 0.12})
        {
            return Err(Error::new(
                422,
                "source_meshing_mismatch",
                "CAD runner meshing must match the accepted source request",
            ));
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn declaration(files: &BTreeMap<String, String>) -> Value {
        let text = files["editable_parameters.py"].trim_ascii();
        serde_json::from_str(
            text.strip_prefix("r\"\"\"")
                .unwrap()
                .strip_suffix("\"\"\"")
                .unwrap(),
        )
        .unwrap()
    }

    #[test]
    fn frozen_washer_requires_the_installed_sources_and_exact_inventory() {
        let project = ProjectGoal::dimensions("40", "8", "4").unwrap();
        let mut files: BTreeMap<_, _> = project
            .files()
            .into_iter()
            .map(|(name, body)| (format!("source/{name}"), body.into_bytes()))
            .collect();
        files.insert(
            "parameters.json".into(),
            br#"{"units":"mm","side_mm":40,"thickness_mm":4,"hole_diameter_mm":8}"#.to_vec(),
        );
        files.insert(
            "source/inventory.json".into(),
            br#"{"dimensions.py":{},"editable_parameters.py":{},"model.py":{}}"#.to_vec(),
        );
        assert!(ProjectGoal::frozen_washer(&files).is_some());
        for (path, replacement) in [
            ("source/model.py", "# same name, different recipe"),
            ("source/dimensions.py", "HOLE_DIAMETER_MM = 8\n"),
            ("source/editable_parameters.py", "# undeclared"),
            (
                "parameters.json",
                r#"{"units":"mm","side_mm":40,"thickness_mm":4,"hole_diameter_mm":9}"#,
            ),
            (
                "source/inventory.json",
                r#"{"dimensions.py":{},"editable_parameters.py":{},"other.py":{}}"#,
            ),
            (
                "source/inventory.json",
                r#"{"dimensions.py":{},"editable_parameters.py":{},"model.py":{},"extra.dat":{}}"#,
            ),
        ] {
            let mut altered = files.clone();
            altered.insert(path.into(), replacement.as_bytes().to_vec());
            assert!(ProjectGoal::frozen_washer(&altered).is_none(), "{path}");
        }
    }

    #[test]
    fn unmarked_declaration_preserves_diameter_and_thickness_only() {
        for (side, maximum) in [("10", 6.0), ("40.50", 36.5), ("200", 196.0)] {
            let goal = ProjectGoal::dimensions(side, "4", "3").unwrap();
            let files = goal.files();
            assert_eq!(
                files.keys().map(String::as_str).collect::<Vec<_>>(),
                ["dimensions.py", "editable_parameters.py", "model.py"],
            );
            let profile = declaration(&files);
            assert_eq!(profile["schema"], crate::source_parameters::PROFILE);
            let entries = profile["parameters"].as_array().unwrap();
            assert_eq!(entries.len(), 2);
            let entry = &entries[0];
            assert_eq!(entry["id"], "hole_diameter_mm");
            assert_eq!(entry["unit"], "mm");
            assert_eq!(entry["minimum"], 2);
            assert_eq!(entry["maximum"].as_f64(), Some(maximum));
            assert_eq!(entry["step"], 0.01);
            assert_eq!(
                entry["source"],
                json!({"path":"dimensions.py", "symbol":"HOLE_DIAMETER_MM"}),
            );
            assert_eq!(
                entries[1],
                json!({
                    "id": "thickness_mm", "unit": "mm", "minimum": 1, "maximum": 30, "step": 0.01,
                    "source": {"path": "dimensions.py", "symbol": "THICKNESS_MM"},
                })
            );
        }
    }

    #[test]
    fn generated_model_uses_dimensions_and_preserves_the_geometry_recipe() {
        let files = ProjectGoal::dimensions("40", "4", "3").unwrap().files();
        assert_eq!(
            files["dimensions.py"],
            "SIDE_MM = 40\nHOLE_DIAMETER_MM = 4\nTHICKNESS_MM = 3\n",
        );
        let model = &files[ENTRYPOINT];
        assert!(
            model.contains("from .dimensions import SIDE_MM, HOLE_DIAMETER_MM, THICKNESS_MM\n")
        );
        for (parameter, symbol) in [
            ("side_mm", "SIDE_MM"),
            ("hole_diameter_mm", "HOLE_DIAMETER_MM"),
            ("thickness_mm", "THICKNESS_MM"),
        ] {
            assert!(model.contains(&format!("    \"{parameter}\": {symbol},\n")));
        }
        assert_eq!(
            model.split_once("def make_model(_variant):\n").unwrap().1,
            "    p = PARAMETERS\n    return (cq.Workplane(\"XY\")\n            .box(p[\"side_mm\"], p[\"side_mm\"], p[\"thickness_mm\"], centered=(True, True, False))\n            .faces(\">Z\").workplane().hole(p[\"hole_diameter_mm\"]).val())\n",
        );
    }

    #[test]
    fn generated_dimensions_keep_integer_and_decimal_literals() {
        for (side, diameter, thickness, expected) in [
            (
                "40",
                "4",
                "3",
                "SIDE_MM = 40\nHOLE_DIAMETER_MM = 4\nTHICKNESS_MM = 3\n",
            ),
            (
                "40.50",
                "4.20",
                "3.25",
                "SIDE_MM = 40.5\nHOLE_DIAMETER_MM = 4.2\nTHICKNESS_MM = 3.25\n",
            ),
        ] {
            let goal = ProjectGoal::dimensions(side, diameter, thickness).unwrap();
            let files = goal.files();
            assert_eq!(files["dimensions.py"], expected);
            let saved = serde_json::to_string(&goal).unwrap();
            let restored = ProjectGoal::read(&saved).unwrap();
            restored.validate().unwrap();
            assert_eq!(restored.files(), files);
        }
    }
}
