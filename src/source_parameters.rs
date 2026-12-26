//! Explicit editable numbers attached to a frozen, verified Python source tree.
use crate::{
    contract::ParameterEdit,
    source_edit::{SourceEdit, SourceGoal, unique_fragment, validate_source_path},
    source_git::verified_tree,
    store::{Error, Result},
};
use rusqlite::Connection;
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    ops::Range,
    path::Path,
};

pub(crate) const PROFILE: &str = "cad-source-parameters/v1";
const DECLARATION_PATH: &str = "source/editable_parameters.py";
const MAX_DECLARATION_BYTES: usize = 16 * 1024;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Binding {
    path: String,
    symbol: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Declaration {
    id: String,
    unit: String,
    minimum: f64,
    maximum: f64,
    step: f64,
    source: Binding,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ProfileFile {
    schema: String,
    parameters: Vec<Declaration>,
}

struct Assignment {
    line: String,
    literal: Range<usize>,
    value: f64,
}

struct Entry {
    declaration: Declaration,
    assignment: Assignment,
    preserve_float: bool,
}

pub(crate) struct Profile {
    commit: String,
    entries: Vec<Entry>,
}

fn invalid_parameter() -> Error {
    Error::new(
        422,
        "invalid_parameter",
        "Supply a declared parameter ID and a value on its range and step",
    )
}

impl Declaration {
    fn allows(&self, value: f64) -> bool {
        let ticks = (value - self.minimum) / self.step;
        value.is_finite()
            && value >= self.minimum
            && value <= self.maximum
            && (ticks - ticks.round()).abs() <= 1e-8
    }

    fn valid(&self) -> bool {
        let ticks = ((self.maximum - self.minimum) / self.step).round();
        identifier(&self.id)
            && self.id.len() <= 64
            && !self.unit.is_empty()
            && self.unit.len() <= 24
            && self.unit.trim() == self.unit
            && !self.unit.chars().any(char::is_control)
            && self.minimum.abs() <= 1e9
            && self.maximum.abs() <= 1e9
            && self.minimum < self.maximum
            && self.step > 0.0
            && (1.0..=1e9).contains(&ticks)
            && self.allows(self.maximum)
            && validate_source_path(&self.source.path).is_ok()
    }
}

impl Profile {
    pub(crate) fn from_verified(commit: String, files: &BTreeMap<String, Vec<u8>>) -> Option<Self> {
        parse_profile(files).map(|entries| Self { commit, entries })
    }

    pub(crate) fn entries(&self) -> Vec<Value> {
        self.entries
            .iter()
            .map(|entry| {
                let d = &entry.declaration;
                json!({"id": d.id, "type": "number", "unit": d.unit, "minimum": d.minimum,
                "maximum": d.maximum, "step": d.step, "value": entry.assignment.value})
            })
            .collect()
    }

    pub(crate) fn edit(self, parameter: ParameterEdit) -> Result<SourceGoal> {
        let entry = self
            .entries
            .into_iter()
            .find(|entry| entry.declaration.id == parameter.parameter_id)
            .filter(|entry| entry.declaration.allows(parameter.value))
            .ok_or_else(invalid_parameter)?;
        let Assignment {
            line,
            literal,
            value,
        } = entry.assignment;
        if value == parameter.value {
            return Err(Error::new(
                422,
                "parameter_unchanged",
                "The value is already present in the base preview",
            ));
        }
        let mut number = parameter.value.to_string();
        if entry.preserve_float && !number.contains('.') {
            number.push_str(".0");
        }
        let mut after = line.clone();
        after.replace_range(literal, &number);
        Ok(SourceGoal::for_parameter(
            self.commit,
            SourceEdit::Replace {
                path: entry.declaration.source.path,
                before: line,
                after,
            },
            parameter,
        ))
    }
}

pub(crate) fn read(root: &Path, conn: &Connection, preview: &str) -> Result<Option<Profile>> {
    let present: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM snapshot_artifacts WHERE preview_id=?1 AND name=?2)",
        [preview, DECLARATION_PATH],
        |row| row.get(0),
    )?;
    if !present {
        return Ok(None);
    }
    let Some((commit, tree)) = verified_tree(root, conn, preview)? else {
        return Ok(None);
    };
    Ok(Profile::from_verified(commit, &tree.files))
}

fn parse_profile(files: &BTreeMap<String, Vec<u8>>) -> Option<Vec<Entry>> {
    let bytes = files.get(DECLARATION_PATH)?;
    if bytes.len() > MAX_DECLARATION_BYTES {
        return None;
    }
    let text = std::str::from_utf8(bytes).ok()?.trim_ascii();
    let json = text.strip_prefix("r\"\"\"")?.strip_suffix("\"\"\"")?;
    let profile: ProfileFile = serde_json::from_str(json).ok()?;
    if !(1..=16).contains(&profile.parameters.len()) {
        return None;
    }
    let mut ids = BTreeSet::new();
    let mut symbols = BTreeSet::new();
    let mut entries = Vec::new();
    // The installed washer recipe uses canonical decimal literals. Preserve
    // the original float convention for every other source producer.
    let washer = crate::source_project::ProjectGoal::frozen_washer(files);
    // Only a byte-exact installed v2 washer can resolve these coupled limits.
    // Legacy declarations keep their original list and ranges, even on a
    // washer whose dimensions.py has always contained a SIDE_MM assignment.
    let limits = match profile.schema.as_str() {
        PROFILE => None,
        crate::source_project::WASHER_PROFILE => {
            Some(washer.as_ref()?.side_minimum_and_hole_maximum())
        }
        _ => return None,
    };
    for mut declaration in profile.parameters {
        let Binding { path, symbol } = &declaration.source;
        if !declaration.valid()
            || !ids.insert(declaration.id.clone())
            || !symbols.insert((path.clone(), symbol.clone()))
        {
            return None;
        }
        if let Some((minimum_side, maximum_hole)) = limits {
            match declaration.id.as_str() {
                "side_mm" => declaration.minimum = minimum_side,
                "hole_diameter_mm" => declaration.maximum = maximum_hole,
                "thickness_mm" => (),
                _ => return None,
            }
        }
        let module = std::str::from_utf8(files.get(&format!("source/{path}"))?).ok()?;
        let assignment = assignments(module)?.remove(symbol)?;
        if !declaration.allows(assignment.value)
            || !unique_fragment(module, &assignment.line[..assignment.literal.start])
        {
            return None;
        }
        entries.push(Entry {
            declaration,
            preserve_float: washer.is_none()
                && assignment.line[assignment.literal.clone()].contains('.'),
            assignment,
        });
    }
    Some(entries)
}

fn identifier(name: &str) -> bool {
    let mut bytes = name.bytes();
    bytes
        .next()
        .is_some_and(|b| b.is_ascii_alphabetic() || b == b'_')
        && bytes.all(|b| b.is_ascii_alphanumeric() || b == b'_')
}

// A parameter module contains only assignments of decimal literals, comments and
// blank lines. Rejecting other Python syntax keeps a matching line unambiguous.
fn assignments(module: &str) -> Option<BTreeMap<String, Assignment>> {
    let mut result = BTreeMap::new();
    for line in module.split_inclusive('\n') {
        let body = line.trim_ascii();
        if body.is_empty() || body.starts_with('#') {
            continue;
        }
        let (left, right) = line.split_once('=')?;
        let symbol = left.trim_ascii_end();
        if !identifier(symbol) || symbol.bytes().any(|b| b.is_ascii_lowercase()) {
            return None;
        }
        let literal = right
            .split_once('#')
            .map_or(right, |(number, _)| number)
            .trim_ascii();
        let value = decimal(literal)?;
        let start = left.len() + 1 + right.len() - right.trim_ascii_start().len();
        let assignment = Assignment {
            line: line.into(),
            literal: start..start + literal.len(),
            value,
        };
        if result.insert(symbol.into(), assignment).is_some() {
            return None;
        }
    }
    Some(result)
}

fn decimal(text: &str) -> Option<f64> {
    let unsigned = text.strip_prefix(['+', '-']).unwrap_or(text);
    let digits = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit());
    let (integer, fraction) = unsigned
        .split_once('.')
        .map_or((unsigned, None), |(i, f)| (i, Some(f)));
    if !digits(integer)
        || (integer.starts_with('0') && integer.len() > 1)
        || fraction.is_some_and(|f| !digits(f))
    {
        return None;
    }
    text.parse::<f64>().ok().filter(|value| value.is_finite())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture(module: &str) -> BTreeMap<String, Vec<u8>> {
        BTreeMap::from([
            (
                DECLARATION_PATH.into(),
                include_bytes!("../tests/fixtures/source_parameter_plate/editable_parameters.py")
                    .to_vec(),
            ),
            ("source/dimensions.py".into(), module.as_bytes().to_vec()),
        ])
    }

    #[test]
    fn binds_the_exact_literal_to_one_direct_patch() {
        let module =
            "# radius in mm\r\nRADIUS_MM = 4.0  # central opening\r\nTHICKNESS_MM = 5.0\r\n";
        let profile = |text| Profile {
            commit: "0".repeat(40),
            entries: parse_profile(&fixture(text)).unwrap(),
        };
        let entry = profile(module).entries();
        assert_eq!(entry[0]["value"], 4.0);
        let parameter = |value| ParameterEdit {
            parameter_id: "opening_radius_mm".into(),
            value,
        };
        let goal = profile(module).edit(parameter(5.0)).unwrap();
        goal.validate().unwrap();
        assert_eq!(goal.parameter, Some(parameter(5.0)));
        let [patch] = goal.edits.as_slice() else {
            panic!("expected one literal patch");
        };
        assert_eq!(patch.path(), "dimensions.py");
        assert_eq!(
            patch.apply(Some(module)).unwrap(),
            module.replacen("4.0", "5.0", 1),
        );
        assert_eq!(
            profile(module).edit(parameter(4.1)).err().unwrap().code,
            "invalid_parameter",
        );
        assert_eq!(
            profile(module).edit(parameter(4.0)).err().unwrap().code,
            "parameter_unchanged",
        );
    }

    #[test]
    fn initial_project_files_bind_one_declared_literal_per_edit() {
        for (side, maximum) in [("40", 36.0), ("40.5", 36.5)] {
            let project = crate::source_project::ProjectGoal::read(&format!(
                r#"{{"command":"create_cad_source_project","side_mm":{side},"hole_diameter_mm":4,"thickness_mm":4}}"#,
            ))
            .unwrap();
            project.validate().unwrap();
            let files = project.files();
            let archived = files
                .iter()
                .map(|(path, text)| (format!("source/{path}"), text.as_bytes().to_vec()))
                .collect();
            let profile = || Profile {
                commit: "0".repeat(40),
                entries: parse_profile(&archived).unwrap(),
            };
            assert_eq!(
                profile().entries(),
                vec![
                    json!({
                        "id": "hole_diameter_mm", "type": "number", "unit": "mm",
                        "value": 4.0, "minimum": 2.0, "maximum": maximum, "step": 0.01,
                    }),
                    json!({
                        "id": "thickness_mm", "type": "number", "unit": "mm",
                        "value": 4.0, "minimum": 1.0, "maximum": 30.0, "step": 0.01,
                    })
                ],
            );
            let thickness = |value| ParameterEdit {
                parameter_id: "thickness_mm".into(),
                value,
            };
            for value in [1.0, 5.25, 30.0] {
                let goal = profile().edit(thickness(value)).unwrap();
                let mut expected = files.clone();
                expected.insert(
                    "dimensions.py".into(),
                    files["dimensions.py"]
                        .replace("THICKNESS_MM = 4\n", &format!("THICKNESS_MM = {value}\n")),
                );
                assert_eq!(project.patched_parameter(&goal).unwrap().files(), expected);
            }
            for invalid in [0.99, 5.001, 30.01] {
                assert_eq!(
                    profile().edit(thickness(invalid)).err().unwrap().code,
                    "invalid_parameter"
                );
            }
            let parameter = |value| ParameterEdit {
                parameter_id: "hole_diameter_mm".into(),
                value,
            };
            let goal = profile().edit(parameter(4.8)).unwrap();
            goal.validate().unwrap();
            let [patch] = goal.edits.as_slice() else {
                panic!("expected one declared hole patch");
            };
            assert_eq!(patch.path(), "dimensions.py");
            let mut candidate = files.clone();
            candidate.insert(
                patch.path().into(),
                patch.apply(Some(&files[patch.path()])).unwrap(),
            );
            assert_eq!(
                candidate["dimensions.py"],
                files["dimensions.py"].replacen(
                    "HOLE_DIAMETER_MM = 4\n",
                    "HOLE_DIAMETER_MM = 4.8\n",
                    1,
                ),
            );
            assert_eq!(candidate["model.py"], files["model.py"]);
            assert_eq!(project.patched_parameter(&goal).unwrap().files(), candidate);
            let mut wrong = profile().edit(parameter(5.2)).unwrap();
            wrong.edits = goal.edits;
            assert!(project.patched_parameter(&wrong).is_err());
            assert_eq!(
                candidate["editable_parameters.py"],
                files["editable_parameters.py"]
            );
            for invalid in [4.801, 1.99, maximum + 0.01] {
                assert_eq!(
                    profile().edit(parameter(invalid)).err().unwrap().code,
                    "invalid_parameter",
                );
            }
        }
    }

    #[test]
    fn washer_edit_returns_to_the_integer_recipe_from_a_fractional_bore() {
        let project = crate::source_project::ProjectGoal::read(
            r#"{"command":"create_cad_source_project","side_mm":40,"hole_diameter_mm":8.8,"thickness_mm":4}"#,
        ).unwrap();
        let mut files: BTreeMap<_, _> = project
            .files()
            .into_iter()
            .map(|(path, text)| (format!("source/{path}"), text.into_bytes()))
            .collect();
        files.insert(
            "parameters.json".into(),
            br#"{"units":"mm","side_mm":40,"thickness_mm":4,"hole_diameter_mm":8.8}"#.to_vec(),
        );
        files.insert(
            "source/inventory.json".into(),
            br#"{"dimensions.py":{},"editable_parameters.py":{},"model.py":{}}"#.to_vec(),
        );
        let goal = Profile {
            commit: "a".repeat(40),
            entries: parse_profile(&files).unwrap(),
        }
        .edit(project.hole_edit("9.00").unwrap())
        .unwrap();
        let after = project.patched_parameter(&goal).unwrap().files();
        assert_eq!(
            after["dimensions.py"],
            "SIDE_MM = 40\nHOLE_DIAMETER_MM = 9\nTHICKNESS_MM = 4\n"
        );
    }

    #[test]
    fn worker_washer_resolves_coupled_limits_without_changing_old_permissions() {
        use crate::source_project::{ProjectDimensions, ProjectGoal, WASHER_PROFILE};
        let dimensions: ProjectDimensions = serde_json::from_value(json!({
            "side_mm":40,"hole_diameter_mm":8,"thickness_mm":4
        }))
        .unwrap();
        let archive = |project: &ProjectGoal| {
            let mut files: BTreeMap<_, _> = project
                .files()
                .into_iter()
                .map(|(name, text)| (format!("source/{name}"), text.into_bytes()))
                .collect();
            let mut params = serde_json::to_value(project).unwrap();
            params
                .as_object_mut()
                .unwrap()
                .retain(|key, _| key.ends_with("_mm"));
            params["units"] = json!("mm");
            files.insert(
                "parameters.json".into(),
                serde_json::to_vec(&params).unwrap(),
            );
            files.insert(
                "source/inventory.json".into(),
                br#"{"dimensions.py":{},"editable_parameters.py":{},"model.py":{}}"#.to_vec(),
            );
            files
        };
        let profile = |project: &ProjectGoal| {
            Profile::from_verified("a".repeat(40), &archive(project)).unwrap()
        };
        let edit = |id: &str, value| ParameterEdit {
            parameter_id: id.into(),
            value,
        };
        let project = dimensions.worker_goal().unwrap();
        let parameters = profile(&project).entries();
        assert_eq!(parameters[0]["maximum"], 36.0);
        assert_eq!(
            parameters[2],
            json!({
                "id":"side_mm","type":"number","unit":"mm","value":40.0,
                "minimum":12.0,"maximum":200.0,"step":0.01
            })
        );
        for value in [11.99, 40.0, 46.001, 200.01] {
            assert!(profile(&project).edit(edit("side_mm", value)).is_err());
        }
        let patch = profile(&project).edit(edit("side_mm", 46.0)).unwrap();
        let wider = project.patched_parameter(&patch).unwrap();
        let mut expected = project.files();
        expected.insert(
            "dimensions.py".into(),
            "SIDE_MM = 46\nHOLE_DIAMETER_MM = 8\nTHICKNESS_MM = 4\n".into(),
        );
        assert_eq!(wider.files(), expected);
        assert_eq!(profile(&wider).entries()[0]["maximum"], 42.0);
        assert!(
            profile(&wider)
                .edit(edit("hole_diameter_mm", 42.01))
                .is_err()
        );
        let next = |parent: &ProjectGoal, id, value| {
            parent
                .patched_parameter(&profile(parent).edit(edit(id, value)).unwrap())
                .unwrap()
        };
        let bored = next(&wider, "hole_diameter_mm", 41.99);
        assert_eq!(profile(&bored).entries()[2]["minimum"], 45.99);
        let narrow = next(&bored, "side_mm", 45.99);
        assert_eq!(profile(&narrow).entries()[0]["maximum"], 41.99);
        let thick = next(&narrow, "thickness_mm", 4.25);
        assert_eq!(profile(&thick).entries()[1]["value"], 4.25);
        assert_eq!(
            profile(&next(&project, "hole_diameter_mm", 2.0)).entries()[2]["minimum"],
            10.0
        );
        let limit = next(&next(&project, "side_mm", 200.0), "hole_diameter_mm", 196.0);
        assert_eq!(profile(&limit).entries()[2]["minimum"], 200.0);
        assert!(profile(&limit).edit(edit("side_mm", 199.99)).is_err());
        assert_eq!(profile(&limit).entries().len(), 3);

        let mut frozen = serde_json::to_value(dimensions.goal().unwrap()).unwrap();
        for count in [2, 1] {
            if count == 1 {
                frozen["diameter_only"] = json!(true);
            }
            let legacy = ProjectGoal::read_frozen_parent(frozen.clone()).unwrap();
            let restored = ProjectGoal::frozen_washer(&archive(&legacy)).unwrap();
            assert_eq!(serde_json::to_value(&restored).unwrap(), frozen);
            assert_eq!(profile(&restored).entries().len(), count);
            assert!(profile(&restored).edit(edit("side_mm", 46.0)).is_err());
            assert!(restored.patched_parameter(&patch).is_err());
            assert_eq!(
                profile(&restored).edit(edit("thickness_mm", 5.0)).is_ok(),
                count == 2
            );
            next(&restored, "hole_diameter_mm", 9.0);
        }
        frozen["parameter_schema"] = json!(WASHER_PROFILE);
        assert!(ProjectGoal::read_frozen_parent(frozen).is_none());
        for name in [
            "source/model.py",
            DECLARATION_PATH,
            "source/dimensions.py",
            "parameters.json",
        ] {
            let mut invalid = archive(&project);
            invalid
                .get_mut(name)
                .unwrap()
                .extend_from_slice(b"\n# foreign");
            assert!(parse_profile(&invalid).is_none());
        }
    }

    #[test]
    fn rejects_executable_or_ambiguous_parameter_modules() {
        let mut undeclared = fixture("RADIUS_MM = 4.0\n");
        undeclared.remove(DECLARATION_PATH);
        assert!(parse_profile(&undeclared).is_none());
        for module in [
            "RADIUS_MM = 4.0\nRADIUS_MM = 5.0\n",
            "RADIUS_MM = 4.0\nLARGE_RADIUS_MM = 5.0\n",
            "RADIUS_MM = 4.0 if True else 5.0\n",
            "\"\"\"\nRADIUS_MM = 4.0\n\"\"\"\n",
            "RADIUS_MM = 4.01\n",
        ] {
            assert!(parse_profile(&fixture(module)).is_none(), "{module}");
        }
    }
}
