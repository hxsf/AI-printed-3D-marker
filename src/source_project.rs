//! The first local design recipe: structured dimensions from the managed decision boundary.
use crate::store::{Error, Result};
use serde::{Deserialize, Deserializer, Serialize, Serializer, de};
use serde_json::{Value, json, value::RawValue};
use std::{collections::BTreeMap, fmt};

const COMMAND: &str = "create_cad_source_project";
pub const ENTRYPOINT: &str = "model.py";
const PART: &str = "square-washer";
const VARIANT: &str = "v1";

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

    // Only an edit job may carry the API's frozen legacy-declaration flag.
    // Neither a new project nor a provider can opt into a different template.
    pub fn read_frozen_parent(mut parent: Value) -> Option<Self> {
        let diameter_only = match parent.as_object_mut()?.remove("diameter_only") {
            None => false,
            Some(Value::Bool(true)) => true,
            _ => return None,
        };
        let mut project = Self::read(&parent.to_string())?;
        project.diameter_only = diameter_only;
        Some(project)
    }

    pub fn validate(&self) -> Result<()> {
        if !(1000..=20000).contains(&self.side_mm.0)
            || !(200..=self.side_mm.0 - 400).contains(&self.hole_diameter_mm.0)
            || !(100..=3000).contains(&self.thickness_mm.0)
        {
            return Err(Self::invalid_dimensions());
        }
        Ok(())
    }

    pub(crate) fn from_parameters(mut values: Value) -> Option<Self> {
        if values.as_object_mut()?.remove("units")? != "mm" || values.as_object()?.len() != 3 {
            return None;
        }
        values["command"] = json!(COMMAND);
        let project = Self::read(&values.to_string())?;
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

    pub(crate) fn with_declaration(mut self, bytes: &[u8]) -> Option<Self> {
        if bytes != self.declaration().as_bytes() {
            self.diameter_only = true;
            if bytes != self.declaration().as_bytes() {
                return None;
            }
        }
        Some(self)
    }

    // The message has already named the diameter and supplied an explicit unit.
    // Reject signed offsets and validate the absolute value before conversion.
    pub(crate) fn hole_edit(&self, mm: &str) -> Option<crate::contract::ParameterEdit> {
        if mm.starts_with('+') {
            return None;
        }
        let hole = Millimetres::parse(mm)?;
        Self {
            command: COMMAND.into(),
            diameter_only: self.diameter_only,
            side_mm: self.side_mm,
            thickness_mm: self.thickness_mm,
            hole_diameter_mm: hole,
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
        let mut declaration = json!({
            "schema": crate::source_parameters::PROFILE,
            "parameters": [{
                "id": "hole_diameter_mm", "unit": "mm",
                "minimum": 2, "maximum": Millimetres(self.side_mm.0.saturating_sub(400)),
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
        format!("r\"\"\"\n{declaration}\n\"\"\"\n")
    }

    pub fn files(&self) -> BTreeMap<String, String> {
        BTreeMap::from([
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
        ])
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
        if expected
            .as_object()
            .unwrap()
            .iter()
            .any(|(key, value)| snapshot.identity[key] != *value)
            || snapshot.parameters
                != json!({"side_mm": self.side_mm, "hole_diameter_mm": self.hole_diameter_mm, "thickness_mm": self.thickness_mm, "units": "mm"})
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
    fn declaration_exposes_diameter_and_thickness_but_never_side() {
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
