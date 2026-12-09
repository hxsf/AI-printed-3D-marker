//! The first local design recipe. User text is parsed as dimensions, never Python.
use crate::{
    contract::StartAttempt,
    source_edit::SourceEdit,
    store::{Error, Result},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

const COMMAND: &str = "create_cad_source_project";
pub const ENTRYPOINT: &str = "model.py";
const PART: &str = "square-washer";
const VARIANT: &str = "v1";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct StartSourceProject {
    expected_input_revision: i64,
    text: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ProjectGoal {
    command: String,
    side_mm: u16,
    hole_diameter_mm: u16,
    thickness_mm: u16,
}

impl StartSourceProject {
    pub(crate) fn plan(self) -> Result<StartAttempt> {
        Ok(StartAttempt {
            expected_input_revision: self.expected_input_revision,
            base_preview_id: None,
            goal: serde_json::to_string(&ProjectGoal::decide(&self.text)?)?,
        })
    }
}

impl ProjectGoal {
    fn decide(text: &str) -> Result<Self> {
        let invalid_text = || {
            Error::new(
                422,
                "source_project_intent",
                "Use: 创建方形垫片 边长 40 mm 孔径 8 mm 厚度 4 mm (whole millimetres)",
            )
        };
        if text.len() > 512 {
            return Err(invalid_text());
        }
        let words: Vec<_> = text.split_whitespace().collect();
        let [
            "创建方形垫片",
            "边长",
            side,
            "mm",
            "孔径",
            diameter,
            "mm",
            "厚度",
            thickness,
            "mm",
        ] = words.as_slice()
        else {
            return Err(invalid_text());
        };
        let number = |s: &str| s.parse::<u16>().map_err(|_| invalid_text());
        let goal = Self {
            command: COMMAND.into(),
            side_mm: number(side)?,
            hole_diameter_mm: number(diameter)?,
            thickness_mm: number(thickness)?,
        };
        goal.validate()?;
        Ok(goal)
    }

    pub fn read(goal: &str) -> Option<Self> {
        serde_json::from_str::<Self>(goal)
            .ok()
            .filter(|goal| goal.command == COMMAND)
    }

    pub fn validate(&self) -> Result<()> {
        if !(10..=200).contains(&self.side_mm)
            || !(2..=self.side_mm.saturating_sub(4)).contains(&self.hole_diameter_mm)
            || !(1..=30).contains(&self.thickness_mm)
        {
            return Err(Error::new(
                422,
                "source_project_dimensions",
                "Use side 10–200 mm, thickness 1–30 mm and hole diameter 2 mm to side minus 4 mm",
            ));
        }
        Ok(())
    }

    pub fn source(&self) -> SourceEdit {
        SourceEdit::Create {
            path: ENTRYPOINT.into(),
            text: format!(
                r#"import cadquery as cq

PARAMETERS = {{
    "side_mm": {},
    "hole_diameter_mm": {},
    "thickness_mm": {},
}}

def make_model(_variant):
    p = PARAMETERS
    return (cq.Workplane("XY")
            .box(p["side_mm"], p["side_mm"], p["thickness_mm"], centered=(True, True, False))
            .faces(">Z").workplane().hole(p["hole_diameter_mm"]).val())
"#,
                self.side_mm, self.hole_diameter_mm, self.thickness_mm,
            ),
        }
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
        crate::source_edit::verify_meshing(&snapshot.manifest, None)
    }
}
