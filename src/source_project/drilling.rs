//! Append a bounded through-cut operation to a verified CadQuery entry point.
//! Only numeric data crosses the provider boundary. The API and cad-agent
//! independently derive the exact same replacement from the selected source.
use super::{ENTRYPOINT, ProjectGoal, WASHER_PROFILE};
use crate::{
    source_edit::{COMMAND, SourceEdit, SourceGoal},
    store::{Error, Result},
};
use serde::{Deserialize, Serialize};
use serde_json::Value;

const MAX_HOLES: usize = 12;
const DECL: &str = "    p[\"through_holes_mm\"] = ";

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Hole {
    pub x_mm: f64,
    pub y_mm: f64,
    pub diameter_mm: f64,
}

fn bad() -> Error {
    Error::new(
        422,
        "invalid_drilling",
        "请检查孔径和孔位。通孔须在板内，不能相交、相切或碰到中心孔，最多 12 个附加孔。",
    )
}

fn hundredths(n: f64) -> Result<i64> {
    if !n.is_finite() || n.abs() > 200. || (n * 100.).round() / 100. != n {
        return Err(bad());
    }
    Ok((n * 100.).round() as i64)
}

impl ProjectGoal {
    pub(crate) fn check_holes(&self) -> Result<()> {
        if self.through_holes_mm.len() > MAX_HOLES {
            return Err(bad());
        }
        let side = i64::from(self.side_mm.0);
        let mut previous = vec![(0_i64, 0_i64, i64::from(self.hole_diameter_mm.0))];
        for hole in &self.through_holes_mm {
            let x = hundredths(hole.x_mm)?;
            let y = hundredths(hole.y_mm)?;
            let d = hundredths(hole.diameter_mm)?;
            if d <= 0
                || 2 * x.abs().max(y.abs()) + d >= side
                || previous
                    .iter()
                    .any(|&(a, b, r)| 4 * ((a - x).pow(2) + (b - y).pow(2)) <= (r + d).pow(2))
            {
                return Err(bad());
            }
            previous.push((x, y, d));
        }
        Ok(())
    }

    pub(crate) fn drillable(&self) -> bool {
        self.parameter_schema == Some(WASHER_PROFILE) && self.through_holes_mm.len() < MAX_HOLES
    }

    pub(crate) fn remaining_holes(&self) -> usize {
        MAX_HOLES - self.through_holes_mm.len()
    }

    // Keep the installed parent entry point intact through its final
    // expression. The only variable source is a serialized numeric array.
    pub(super) fn model_source(&self, original: &str) -> String {
        if self.through_holes_mm.is_empty() {
            return original.to_owned();
        }
        let (prefix, expression) = original
            .split_once("    return ")
            .expect("installed entry point");
        let holes = serde_json::to_string(&self.through_holes_mm).expect("finite holes");
        format!(
            "{prefix}{DECL}{holes}\n    solid = {expression}{}",
            r#"    for h in p["through_holes_mm"]:
        origin = cq.Vector(h["x_mm"], h["y_mm"], 0)
        tool = cq.Solid.makeCylinder(h["diameter_mm"] / 2, p["thickness_mm"], origin)
        solid = solid.cut(tool)
    return solid
"#
        )
    }

    pub(crate) fn drill(
        &self,
        commit: &str,
        parent_source: &str,
        added: Vec<Hole>,
    ) -> Result<SourceGoal> {
        if !self.drillable() || added.is_empty() || parent_source != self.files()[ENTRYPOINT] {
            return Err(bad());
        }
        let mut next = self.clone();
        next.through_holes_mm.extend(added);
        next.validate()?;
        let before = parent_source
            .split_once("    p = PARAMETERS\n")
            .ok_or_else(bad)?
            .1;
        let updated = next.files();
        let after = updated[ENTRYPOINT]
            .split_once("    p = PARAMETERS\n")
            .ok_or_else(bad)?
            .1;
        let edit = SourceEdit::Replace {
            path: ENTRYPOINT.into(),
            before: before.into(),
            after: after.into(),
        };
        let goal = SourceGoal {
            command: COMMAND.into(),
            source_commit_id: commit.into(),
            edits: vec![edit],
            text: None,
            message: None,
            target_pick: None,
            model_intent: None,
            parameter: None,
        };
        self.patched_source(&goal)?;
        Ok(goal)
    }

    // Never run a replacement as supplied. Reconstruct the installed program
    // from its typed literals, then require exact byte equality after patching.
    pub fn patched_source(&self, goal: &SourceGoal) -> Result<Self> {
        if goal.parameter.is_some() {
            return self.patched_parameter(goal);
        }
        goal.validate()?;
        let [edit @ SourceEdit::Replace { path, after, .. }] = goal.edits.as_slice() else {
            return Err(bad());
        };
        if !self.drillable() || path != ENTRYPOINT || goal.text.is_some() || goal.message.is_some()
        {
            return Err(bad());
        }
        let line = after
            .lines()
            .next()
            .and_then(|s| s.strip_prefix(DECL))
            .ok_or_else(bad)?;
        let mut next = self.clone();
        next.through_holes_mm = serde_json::from_str(line).map_err(|_| bad())?;
        let prior = &self.through_holes_mm;
        if next.through_holes_mm.len() <= prior.len() || !next.through_holes_mm.starts_with(prior) {
            return Err(bad());
        }
        next.validate()?;
        if edit.apply(Some(&self.files()[ENTRYPOINT]))? != next.files()[ENTRYPOINT] {
            return Err(bad());
        }
        Ok(next)
    }

    pub(crate) fn validate_cut(&self, parent: &Self, diff: &Value) -> Result<()> {
        let holes = &self.through_holes_mm[parent.through_holes_mm.len()..];
        let removed = holes
            .iter()
            .map(|h| std::f64::consts::PI * (h.diameter_mm / 2.).powi(2))
            .sum::<f64>()
            * f64::from(self.thickness_mm.0)
            / 100.;
        let regions = &diff["changes"][0]["regions"];
        if diff["changes"].as_array().map(Vec::len) != Some(1)
            || !regions["added"].is_null()
            || regions["removed"]["solid_count"].as_u64() != Some(holes.len() as u64)
            || regions["removed"]["volume_mm3"]
                .as_f64()
                .is_none_or(|actual| (actual - removed).abs() > 1e-4)
        {
            return Err(Error::invalid(
                "Drill result must remove exactly the selected through cylinders",
            ));
        }
        Ok(())
    }
}
