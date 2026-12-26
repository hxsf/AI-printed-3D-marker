//! The selected proposal port sees an allowlisted observation, never a CAD
//! environment. The API retains ownership of the pick and independently
//! checks the proposal against the current user's evidence.
use super::{
    Trial,
    continuation::{Parent, Step},
    intent::{Intent, Missing},
    lineage::{Decision, Operation, Rejection},
    pcb_inspect, stale,
};
use crate::{
    snapshot::hash,
    store::{Error, Result},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use uuid::Uuid;

const RULES: &str = "只操作当前选中版本和精确面，只使用列出的驱动、操作和毫米单位。\
只询问缺项，冲突或歧义先澄清。不得猜测数值或把取消当作编辑。\
保持原件与固定部位不动。净空依据缺失先问。验证失败不交候选。\
只能返回一个结构化决定 ask、edit 或 reject，禁止返回代码、路径、脚本或工具调用。";

pub(crate) fn invalid() -> Error {
    Error::new(
        422,
        "invalid_selected_decision",
        "提案与当前选区、缺项或用户给出的毫米数不一致。",
    )
}

pub(crate) fn unsupported() -> Error {
    Error::new(
        422,
        "unsupported_selected_request",
        "无法确认该操作，请检查选区和毫米数。",
    )
}

pub(crate) fn disabled() -> Error {
    Error::new(
        409,
        "selected_agent_unavailable",
        "此会话未授权当前选区决策模式，请检查本机设置。",
    )
}

// Opaque, project-scoped selection handles are stable across the exact
// pending answer. The auto-incrementing message ID does not exist before
// INSERT. The initial submission UUID binds the original turn instead.
#[derive(Clone, Copy, Debug, PartialEq, Serialize, Deserialize)]
pub(super) struct Scope {
    project: [u8; 16],
    submission: [u8; 16],
}

impl Scope {
    pub(super) fn new(project: &str, original: &str) -> Result<Self> {
        Ok(Self {
            project: Uuid::parse_str(project).map_err(|_| stale())?.into_bytes(),
            submission: Uuid::parse_str(original).map_err(|_| stale())?.into_bytes(),
        })
    }

    pub(super) fn bind(project: &str, submission: &str, prior: Option<&Trial>) -> Result<Self> {
        let new = Self::new(project, submission)?;
        if let Some(prior) = prior {
            let old = prior.intent.selected.ok_or_else(stale)?;
            if prior.status != "awaiting_input"
                || old.project != new.project
                || prior.intent.missing_fields() != [Missing::OperandMm]
            {
                return Err(stale());
            }
            return Ok(old);
        }
        Ok(new)
    }

    fn selection_id(self, inspection: &Value) -> Result<String> {
        let mut root = inspection.clone();
        root["message_id"] = json!(0);
        Ok(hash(&serde_json::to_vec(&(self, root))?))
    }

    // Admission and claim repeat this local check against the exact message
    // that is being stored or was stored. It never re-enters the proposal port.
    pub(super) fn check(self, intent: Intent, text: &str, pending: bool) -> Result<()> {
        let amount = evidence(text, pending).map_err(|_| stale())?;
        if intent != Intent::increment(self, amount) {
            return Err(stale());
        }
        Ok(())
    }
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Reference {
    model_uid: String,
    part_id: String,
    version: String,
    preview_id: String,
    geometry_sha256: String,
    kind: String,
    element_id: String,
}

#[derive(Serialize)]
struct Driver {
    driver_id: &'static str,
    current_mm: f64,
    range_mm: [f64; 2],
    resolution_mm: f64,
    ops: [Operation; 1],
    frame: &'static str,
    axis: &'static str,
    effect_sign: i8,
    dependents: &'static [&'static str],
}

#[derive(Serialize)]
struct Observation {
    schema: &'static str,
    selection_id: String,
    reference: Reference,
    anchor_mm: [f64; 3],
    normal: [f64; 3],
    feature: &'static str,
    driver: Driver,
    required: [Missing; 1],
}

impl Observation {
    fn from_pick(scope: Scope, pick: &Value) -> Result<Self> {
        let identity = &pick["cad_identity"];
        let profile = pcb_inspect::selected_profile(identity, &pick["binding"])?;
        let pcb_inspect::Increment {
            name,
            range,
            effect,
            dependents,
        } = profile.increment.ok_or_else(stale)?;
        let native = &pick["cad_reference"];
        let reference: Reference = serde_json::from_value(native.clone()).map_err(|_| stale())?;
        let anchor_mm: [f64; 3] =
            serde_json::from_value(pick["anchor_mm"].clone()).map_err(|_| stale())?;
        let expected_driver = json!({"name":name,"value_mm":range[0],"frame":"assembly",
                                  "axis":"Z","dependents":dependents});
        if pick["feature"] != profile.feature
            || pick["driver"] != expected_driver
            || pick["write_supported"] != false
            || pick["intent"] != "inspect"
            || pick["missing_measurements"] != json!(["operand_mm"])
            || pick["normal"] != json!([0.0, 0.0, 1.0])
            || if super::rect::dynamic(pick) {
                !super::rect::Binding::read(&pick["binding"])?.anchor(&anchor_mm)
            } else {
                anchor_mm[2] != profile.z
            }
            || !anchor_mm.iter().all(|v| v.is_finite())
            || pick["reference"]["kind"] != "face"
            || pick["reference"]["preview_id"] != pick["source_context"]["base_preview_id"]
            || pick["reference"]["entity_id"]
                != format!("{}/{}", profile.part, reference.element_id)
            || reference.kind != "face"
            || reference.part_id != profile.part
            || !reference
                .preview_id
                .strip_prefix("preview-")
                .is_some_and(super::history::is_digest)
            || ["model_uid", "version", "preview_id", "geometry_sha256"]
                .iter()
                .any(|k| native[*k] != identity[*k])
            || !reference
                .element_id
                .strip_prefix("face-")
                .is_some_and(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()))
        {
            return Err(stale());
        }
        Ok(Self {
            schema: "selected-cad-observation/v1",
            selection_id: scope.selection_id(pick)?,
            reference,
            anchor_mm,
            normal: [0., 0., 1.],
            feature: profile.feature,
            driver: Driver {
                driver_id: name,
                current_mm: range[0],
                range_mm: range,
                resolution_mm: 0.01,
                ops: [Operation::Add],
                frame: "assembly",
                axis: "Z",
                effect_sign: effect,
                dependents,
            },
            required: [Missing::OperandMm],
        })
    }

    fn continued(scope: Scope, pick: &Value, parent: &Parent) -> Result<Self> {
        // Keep the real R pick as evidence. The prompt receives only the
        // opaque new handle and bounds for the confirmed, measured parent.
        let mut observation = Self::from_pick(scope, pick)?;
        if !super::rect::dynamic(pick) {
            return Err(stale());
        }
        observation.selection_id = hash(&serde_json::to_vec(&(
            super::continuation::KIND,
            scope,
            pick,
            &parent.origin,
            parent.version(),
            &parent.archive["confirmation_id"],
            &parent.archive["floor_reference"],
            parent.before100,
        ))?);
        observation.driver.current_mm = parent.depth();
        observation.driver.range_mm[0] = parent.depth();
        Ok(observation)
    }

    // Both drivers share the same positive increment contract. The sign
    // describes the geometric effect, never the sign of the user quantity.
    fn expected(&self, amount: Option<f64>) -> Result<Decision> {
        let Some(amount) = amount else {
            return Ok(Decision::Ask {
                missing: self.required.to_vec(),
            });
        };
        let scaled = (amount * 100.).round();
        if !amount.is_finite() || amount <= 0. || scaled / 100. != amount {
            return Err(invalid());
        }
        if (self.driver.current_mm * 100.).round() + scaled
            > (self.driver.range_mm[1] * 100.).round()
        {
            return Ok(Decision::Reject {
                reason: Rejection::OutsideDriverRange,
            });
        }
        Ok(Decision::Edit {
            selection_id: self.selection_id.clone(),
            driver_id: self.driver.driver_id.to_owned(),
            op: Operation::Add,
            operand_mm: amount,
        })
    }
}

pub(super) fn expected_continuation(
    pick: &Value,
    intent: Intent,
    parent: &Parent,
) -> Result<Decision> {
    let scope = intent.selected.ok_or_else(stale)?;
    Observation::continued(scope, pick, parent)?.expected(intent.magnitude_mm())
}

pub(super) fn expected(pick: &Value, intent: Intent) -> Result<Decision> {
    let scope = intent.selected.ok_or_else(stale)?;
    Observation::from_pick(scope, pick)?.expected(intent.magnitude_mm())
}

#[derive(Serialize)]
struct Prompt<'a> {
    system: &'static str,
    text: &'a str,
    observation: &'a Observation,
    pending: Option<&'a [Missing]>,
}

trait Port {
    fn propose(&self, prompt: &Prompt<'_>) -> Result<Vec<u8>>;
}

// This closed, explicit offline demonstration cannot open files, dispatch
// tools, call a provider or choose a new face.
struct Replay;
impl Port for Replay {
    fn propose(&self, prompt: &Prompt<'_>) -> Result<Vec<u8>> {
        if prompt.text.len() > 512 {
            return Err(unsupported());
        }
        let obs = prompt.observation;
        let text = prompt.text.trim().trim_end_matches('。');
        let proposal = if prompt.pending.is_none() {
            match (obs.driver.driver_id, text) {
                ("Pocket.Length", "这个槽再深一点")
                | (
                    "Left.Height",
                    "把选中的左方柱加高" | "把选中的左柱加高" | "加高选中的左柱" | "加高",
                ) => json!({"kind":"ask","missing":["operand_mm"]}),
                _ => return Err(unsupported()),
            }
        } else {
            // A separate validator below requires an unambiguous quantity
            // and rejects cancellations, extra instructions and invalid units.
            let scalar = text
                .strip_suffix("毫米")
                .or_else(|| text.strip_suffix("mm"))
                .unwrap_or(text);
            let n = scalar.trim().parse::<f64>().map_err(|_| unsupported())?;
            if !n.is_finite() {
                return Err(unsupported());
            }
            if n + obs.driver.current_mm > obs.driver.range_mm[1] {
                json!({"kind":"reject","reason":"outside_driver_range"})
            } else {
                json!({"kind":"edit","selection_id":obs.selection_id,
                       "driver_id":obs.driver.driver_id,"op":"add","operand_mm":n})
            }
        };
        Ok(serde_json::to_vec(&proposal)?)
    }
}

pub(super) fn evidence(text: &str, pending: bool) -> Result<Option<f64>> {
    if !pending {
        // No free-standing quantity can authorize a change in this two-turn
        // demonstration. Only a request for the increment can be returned.
        if text.chars().any(|ch| ch.is_numeric()) {
            return Err(invalid());
        }
        return Ok(None);
    }
    let text = text.trim().trim_end_matches('。');
    // The pending question explicitly requested mm. Bare replies use
    // exactly that unit. No signs, exponents, internal spaces or alternatives.
    let number = text
        .strip_suffix("毫米")
        .or_else(|| text.strip_suffix("mm"))
        .unwrap_or(text)
        .trim();
    let (integer, fraction) = number.split_once('.').unwrap_or((number, "0"));
    if !(1..=2).contains(&integer.len())
        || !(1..=2).contains(&fraction.len())
        || !integer
            .bytes()
            .chain(fraction.bytes())
            .all(|v| v.is_ascii_digit())
    {
        return Err(invalid());
    }
    Ok(Some(number.parse::<f64>().map_err(|_| invalid())?))
}

pub(super) struct Proposal {
    pub(super) intent: Intent,
    pub(super) decision: Decision,
}

fn propose(
    port: &impl Port,
    obs: &Observation,
    scope: Scope,
    text: &str,
    pending: bool,
) -> Result<Proposal> {
    let input = Prompt {
        system: RULES,
        text,
        observation: obs,
        pending: pending.then_some(&obs.required),
    };
    let bytes = port.propose(&input)?;
    if bytes.len() > 1024 {
        return Err(invalid());
    }
    let decision: Decision = serde_json::from_slice(&bytes).map_err(|_| invalid())?;
    let amount = evidence(text, pending)?;
    if decision != obs.expected(amount)? {
        return Err(invalid());
    }
    Ok(Proposal {
        intent: Intent::increment(scope, amount),
        decision,
    })
}

// Never serialize Prompt or Observation for Responses. Only this allowlist
// crosses the provider boundary. Keep the projection and its native identity
// for independent verification inside the API.
pub(crate) struct Inquiry {
    continuation: Option<Step>,
    observation: Observation,
    scope: Scope,
    amount: Option<f64>,
    text: String,
}

impl Inquiry {
    pub(super) fn continued(
        scope: Scope,
        pick: &Value,
        text: &str,
        parent: &Parent,
        replying: bool,
    ) -> Result<Self> {
        let observation = Observation::continued(scope, pick, parent)?;
        let step = parent.step(text, replying)?;
        let amount = step.amount();
        if matches!(observation.expected(amount)?, Decision::Reject { .. }) {
            return Err(stale());
        }
        Ok(Self {
            continuation: Some(step),
            observation,
            scope,
            amount,
            text: text.into(),
        })
    }

    pub(super) fn new(scope: Scope, pick: &Value, text: &str, pending: bool) -> Result<Self> {
        if text.trim().is_empty() || text.len() > 512 {
            return Err(unsupported());
        }
        let observation = Observation::from_pick(scope, pick)?;
        let amount = evidence(text, pending)?;
        observation.expected(amount)?;
        Ok(Self {
            continuation: None,
            observation,
            scope,
            amount,
            text: text.into(),
        })
    }

    fn payload(&self) -> Value {
        let obs = &self.observation;
        let driver = &obs.driver;
        let instructions = if let Some(step) = self.continuation {
            let stage = match step {
                Step::Ask => {
                    "用户明确要再加深，但尚未给出增量。只能追问 operand_mm 或拒绝，禁止猜数。"
                }
                Step::Answer(_) => {
                    "本句回答刚才所问的加深量，单位毫米。只复制本句唯一的正增量和给定的 selection_id、driver_id，操作为 add。"
                }
                Step::Direct(_) => {
                    "本句是完整的相对加深指令。只复制本步正增量和给定的 selection_id、driver_id，操作为 add。"
                }
                Step::Target { .. } => {
                    "本句独立指定最终槽深。按百分之一毫米计算目标槽深减 current_mm，将正差值以毫米填入 operand_mm。照抄 selection_id、driver_id，操作为 add。"
                }
            };
            format!(
                "{RULES} 目标已由工作台选定，不得更换。{stage} range_mm 是绝对深度范围，增量上限等于上界减 current_mm。\
                 加深沿负 Z，operand_mm 必须为正。旧深度、最终深度和余量都不能充当增量。无法确定时返回 unsupported_request。"
            )
        } else {
            format!(
                "{RULES} 本轮只允许提议一次正增量。首句只可追问 operand_mm 或拒绝。\
            补答只可原样复制唯一明确的正毫米数、selection_id 与 driver_id，操作为 add。\
            正增量的几何方向由 effect_sign 指定，不得更改数值符号。取消、含糊、无关或非当前操作返回 unsupported_request。\
            仅明确超过给定范围时返回 outside_driver_range。"
            )
        };
        json!({"instructions":instructions,"input":{
            "schema":"selected-cad-input/v1","text":self.text,"pending":self.amount.map(|_|obs.required.as_slice()),
            "selection_id":obs.selection_id,"feature":obs.feature,"required":obs.required,
            "driver":{"driver_id":driver.driver_id,"current_mm":driver.current_mm,
                "range_mm":driver.range_mm,"resolution_mm":driver.resolution_mm,
                "ops":driver.ops,"frame":driver.frame,"axis":driver.axis,"effect_sign":driver.effect_sign}
        }})
    }

    fn validate(&self, raw: &[u8]) -> Result<Proposal> {
        use serde_json::value::RawValue;
        #[derive(Deserialize)]
        #[serde(deny_unknown_fields)]
        struct Output {
            decision: Box<RawValue>,
        }
        #[derive(Deserialize)]
        #[serde(deny_unknown_fields)]
        struct Rejected {
            kind: String,
            reason: String,
        }
        #[derive(Deserialize)]
        #[serde(deny_unknown_fields)]
        struct Edit {
            kind: String,
            selection_id: String,
            driver_id: String,
            op: String,
            operand_mm: Box<RawValue>,
        }

        // Decode named objects from the unmodified output_text. Going through
        // Value first would lose duplicate fields and round numeric tokens.
        if raw.len() > 4096 || raw.iter().find(|b| !b.is_ascii_whitespace()) != Some(&b'{') {
            return Err(invalid());
        }
        let out: Output = serde_json::from_slice(raw).map_err(|_| invalid())?;
        let d = out.decision.get();
        if !d.starts_with('{') {
            return Err(invalid());
        }
        if let Ok(reject) = serde_json::from_str::<Rejected>(d)
            && reject.kind == "reject"
            && reject.reason == "unsupported_request"
        {
            return Err(unsupported());
        }
        let expected = self.observation.expected(self.amount)?;
        let decision = if matches!(expected, Decision::Edit { .. }) {
            let edit: Edit = serde_json::from_str(d).map_err(|_| invalid())?;
            let n = edit.operand_mm.get();
            if edit.kind != "edit"
                || edit.op != "add"
                || !n.bytes().all(|b| b.is_ascii_digit() || b == b'.')
            {
                return Err(invalid());
            }
            Decision::Edit {
                selection_id: edit.selection_id,
                driver_id: edit.driver_id,
                op: Operation::Add,
                operand_mm: evidence(n, true)?.ok_or_else(invalid)?,
            }
        } else {
            let parsed = serde_json::from_str::<Decision>(d).map_err(|_| invalid())?;
            if serde_json::from_str::<Value>(d).map_err(|_| invalid())? != json!(parsed) {
                return Err(invalid());
            }
            parsed
        };
        if decision != expected {
            return Err(invalid());
        }
        Ok(Proposal {
            intent: Intent::increment(self.scope, self.amount),
            decision,
        })
    }

    pub(super) async fn decide(
        &self,
        call: &crate::provider::selected::Call,
    ) -> std::result::Result<Proposal, &'static str> {
        let raw = call.propose(&self.payload()).await;
        let outcome = raw.and_then(|raw| {
            self.validate(&raw).map_err(|e| match e.code {
                "unsupported_selected_request" => "unsupported",
                _ => "invalid",
            })
        });
        call.decision(match &outcome {
            Ok(Proposal {
                decision: Decision::Ask { .. },
                ..
            }) => "ask",
            Ok(Proposal {
                decision: Decision::Edit { .. },
                ..
            }) => "edit",
            Ok(Proposal {
                decision: Decision::Reject { .. },
                ..
            }) => "reject",
            Err(tag) => tag,
        });
        outcome
    }
}

// Structured local diagnostics contain only server/request UUIDs, stages
// and outcomes. Count at call sites, not by inspecting persisted statuses.
pub(super) fn trace(submission: &str, request: &str, stage: &str, outcome: &str, calls: u8) {
    eprintln!(
        "selected-agent {}",
        json!({"submission_id":submission,"request_id":request,
        "stage":stage,"outcome":outcome,"calls":calls,"mode":"replay-v1"})
    );
}

pub(super) fn decide(
    scope: Scope,
    pick: &Value,
    turn: &super::Turn<'_>,
    request: &str,
) -> Result<Proposal> {
    let observation = Observation::from_pick(scope, pick)?;
    let outcome = propose(
        &Replay,
        &observation,
        scope,
        turn.text,
        turn.submission.target.reply_to.is_some(),
    );
    let label = match outcome.as_ref().map(|p| &p.decision) {
        Ok(Decision::Ask { .. }) => "ask",
        Ok(Decision::Edit { .. }) => "edit",
        Ok(Decision::Reject { .. }) => "reject",
        Err(e) => e.code,
    };
    trace(turn.id, request, "decide", label, 1);
    trace(turn.id, request, "online_provider", "offline_only", 0);
    outcome
}

#[cfg(test)]
pub(super) mod tests {
    use super::*;
    use std::cell::RefCell;

    // Only the Rust boundary is under test here. Real projection and the
    // private channel are exercised by selected_agent_http.py.
    pub(in crate::api::pcb_trial) fn fixture(pocket: bool) -> (Scope, Value) {
        let (uid, part, version, geometry, feature, face_part, name, before, point, dependents) =
            if pocket {
                (
                    "public-freecad-partdesign",
                    "Body",
                    "partdesign-v1",
                    "b67e2d9ebfc48b871e7b35d27958d93d5a298876207f2efc4b144cebfb03979c",
                    "Pocket",
                    "Body",
                    "Pocket.Length",
                    15.,
                    [0., 0., -15.],
                    json!(["Pocket001", "Pocket002"]),
                )
            } else {
                (
                    "public-review-fixture-r1",
                    "fixture-assembly",
                    "r1-native-v1",
                    "29bffeb890a03fdbccf900a398cb2c39f501b7256d06967e32df653d017cf8d3",
                    "left",
                    "left",
                    "Left.Height",
                    10.,
                    [9., 12., 13.],
                    json!([]),
                )
            };
        let id = json!({"model_uid":uid,"part_id":part,"version":version,
            "preview_id":format!("preview-{}","b".repeat(64)),"geometry_sha256":geometry});
        let mut reference = id.clone();
        reference["part_id"] = json!(face_part);
        reference["element_id"] = json!("face-0022");
        reference["kind"] = json!("face");
        let project = Uuid::new_v4().to_string();
        let scope = Scope::new(&project, &Uuid::new_v4().to_string()).unwrap();
        (
            scope,
            json!({"message_id":0,"session_id":"owner","attachment_id":"private_annotation",
            "manifest_sha256":"a".repeat(64),"cad_reference":reference,"cad_identity":id,
            "source_context":{"base_preview_id":"root","source_commit_id":"private_commit",
                              "expected_input_revision":1},
            "reference":{"preview_id":"root","kind":"face","entity_id":format!("{face_part}/face-0022")},
            "intent":"inspect","feature":feature,"anchor_mm":point,"normal":[0.,0.,1.],
            "driver":{"name":name,"value_mm":before,"axis":"Z","frame":"assembly","dependents":dependents},
            "write_supported":false,"missing_measurements":["operand_mm"]}),
        )
    }

    struct Controlled(Value);
    impl Port for Controlled {
        fn propose(&self, _: &Prompt<'_>) -> Result<Vec<u8>> {
            Ok(serde_json::to_vec(&self.0)?)
        }
    }

    #[derive(Default)]
    struct Spy(RefCell<Vec<Value>>);
    impl Port for Spy {
        fn propose(&self, prompt: &Prompt<'_>) -> Result<Vec<u8>> {
            self.0.borrow_mut().push(json!(prompt));
            Replay.propose(prompt)
        }
    }

    #[test]
    fn both_drivers_use_the_same_bounded_prompt_and_controlled_decision_port() {
        for (pocket, question, answer, driver, sign, range) in [
            (
                true,
                "这个槽再深一点",
                "2 毫米",
                "Pocket.Length",
                -1,
                [15., 17.],
            ),
            (
                false,
                "把选中的左方柱加高",
                "1 毫米",
                "Left.Height",
                1,
                [10., 11.],
            ),
        ] {
            let (scope, mut pick) = fixture(pocket);
            let obs = Observation::from_pick(scope, &pick).unwrap();
            let port = Spy::default();
            let ask = propose(&port, &obs, scope, question, false).unwrap();
            assert_eq!(ask.intent.missing_fields(), [Missing::OperandMm]);
            assert_eq!(
                json!(ask.decision),
                json!({"kind":"ask","missing":["operand_mm"]})
            );
            assert!(ask.intent.job("test", &pick).is_err());
            pick["message_id"] = json!(42);
            let same = Observation::from_pick(scope, &pick).unwrap();
            assert_eq!(same.selection_id, obs.selection_id);
            let edit = propose(&port, &same, scope, answer, true).unwrap();
            assert!(scope.check(edit.intent, answer, true).is_ok());
            assert!(scope.check(edit.intent, answer, false).is_err());
            assert!(scope.check(edit.intent, "0.01 mm", true).is_err());
            assert!(scope.check(edit.intent, "取消", true).is_err());
            assert_eq!(edit.decision, expected(&pick, edit.intent).unwrap());
            assert_eq!(
                json!(edit.decision),
                json!({"kind":"edit","selection_id":obs.selection_id,
                "driver_id":driver,"op":"add","operand_mm":range[1]-range[0]})
            );
            let prompts = port.0.borrow();
            assert_eq!(prompts.len(), 2);
            assert_eq!(prompts[0]["pending"], Value::Null);
            assert_eq!(prompts[1]["pending"], json!(["operand_mm"]));
            assert_eq!(prompts[1]["text"], answer);
            assert!(!prompts[1].to_string().contains(question));
            for prompt in prompts.iter() {
                assert_eq!(prompt["system"], RULES);
                assert_eq!(prompt.as_object().unwrap().len(), 4);
                let shown = &prompt["observation"];
                assert_eq!(shown["schema"], "selected-cad-observation/v1");
                assert_eq!(shown["reference"], pick["cad_reference"]);
                assert_eq!(shown["driver"]["effect_sign"], sign);
                assert_eq!(shown["driver"]["range_mm"], json!(range));
                assert_eq!(shown["driver"]["resolution_mm"], 0.01);
                assert_eq!(shown["driver"]["ops"], json!(["add"]));
                assert_eq!(shown["required"], json!(["operand_mm"]));
                for private in [
                    "session_id",
                    "source_commit_id",
                    "manifest_sha256",
                    "message_id",
                    "attachment_id",
                    "private_annotation",
                    "private_commit",
                    "write_supported",
                    "path",
                ] {
                    assert!(!prompt.to_string().contains(private), "{private}");
                }
            }
        }
    }

    #[test]
    fn a_plausible_but_unbound_proposal_cannot_authorize_work() {
        for pocket in [true, false] {
            let (scope, pick) = fixture(pocket);
            let obs = Observation::from_pick(scope, &pick).unwrap();
            let valid = json!({"kind":"edit","selection_id":obs.selection_id,
                            "driver_id":obs.driver.driver_id,"op":"add","operand_mm":1});
            assert!(propose(&Controlled(valid.clone()), &obs, scope, "1毫米", true).is_ok());
            for (field, wrong) in [
                ("kind", json!("execute")),
                ("selection_id", json!("previous")),
                ("driver_id", json!("Pocket002.Length")),
                ("driver_id", json!("Right.Height")),
                ("op", json!("set")),
                ("operand_mm", json!(0.5)),
                ("operand_mm", json!(1.001)),
                ("operand_mm", json!("1")),
                ("operand_mm", json!(-1)),
                ("operand_mm", Value::Null),
                ("old_mm", json!(15)),
                ("path", json!("model.FCStd")),
                ("unit", json!("cm")),
                ("script", json!("custom")),
                ("verified", json!(true)),
                ("axis", json!("X")),
            ] {
                let mut bad = valid.clone();
                bad[field] = wrong;
                assert!(
                    propose(&Controlled(bad), &obs, scope, "1毫米", true).is_err(),
                    "{field}"
                );
            }
            for text in [
                "取消",
                "不要加深1毫米",
                "-1 mm",
                "+1 mm",
                "1 cm",
                "0.1 cm",
                "1e0mm",
                "1 与 2 毫米",
                "1 0 mm",
                "1.000 mm",
                "NaN",
                "inf",
                "这个槽再深一点",
            ] {
                assert!(
                    propose(&Controlled(valid.clone()), &obs, scope, text, true).is_err(),
                    "{text}"
                );
            }
            assert!(propose(&Controlled(valid.clone()), &obs, scope, "1毫米", false).is_err());
            for bad in [
                json!({"kind":"ask","missing":["direction"]}),
                json!({"kind":"ask","missing":[]}),
                json!({"kind":"reject","reason":"outside_driver_range"}),
            ] {
                assert!(propose(&Controlled(bad), &obs, scope, "1毫米", true).is_err());
            }
            for bad in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY, 0., -1., 0.001] {
                assert!(obs.expected(Some(bad)).is_err());
            }
            assert!(matches!(
                obs.expected(Some(0.01)).unwrap(),
                Decision::Edit { .. }
            ));
            assert!(matches!(
                obs.expected(Some(2.01)).unwrap(),
                Decision::Reject { .. }
            ));
            let stale = Controlled(valid);
            for key in ["attachment_id", "session_id", "manifest_sha256"] {
                let mut changed = pick.clone();
                changed[key] = json!("changed");
                let replacement = Observation::from_pick(scope, &changed).unwrap();
                assert!(propose(&stale, &replacement, scope, "1毫米", true).is_err());
            }
            let different =
                Scope::new(&Uuid::new_v4().to_string(), &Uuid::new_v4().to_string()).unwrap();
            assert_ne!(different.selection_id(&pick).unwrap(), obs.selection_id);
        }
    }

    #[test]
    fn no_observation_from_a_mismatched_profile_or_unverified_face() {
        let (scope, pick) = fixture(true);
        for (pointer, value) in [
            ("/feature", json!("Pocket002")),
            ("/driver/name", json!("Pocket002.Length")),
            ("/driver/value_mm", json!(17.)),
            ("/driver/frame", json!("screen")),
            ("/driver/axis", json!("X")),
            ("/driver/dependents", json!(["Pocket001"])),
            ("/normal/2", json!(-1.)),
            ("/anchor_mm/2", json!(-14.99)),
            ("/cad_reference/part_id", json!("Pocket")),
            ("/cad_reference/element_id", json!("face-0001")),
            ("/cad_identity/geometry_sha256", json!("0".repeat(64))),
            ("/cad_reference/preview_id", json!("root")),
            ("/reference/kind", json!("edge")),
            ("/reference/preview_id", json!("foreign")),
            ("/write_supported", json!(true)),
        ] {
            let mut altered = pick.clone();
            *altered.pointer_mut(pointer).unwrap() = value;
            assert!(
                Observation::from_pick(scope, &altered).is_err(),
                "{pointer}"
            );
        }
        let mut invalid_id = pick.clone();
        for key in ["cad_identity", "cad_reference"] {
            invalid_id[key]["preview_id"] = json!("/untrusted/path");
        }
        assert!(Observation::from_pick(scope, &invalid_id).is_err());
        let mut extra = pick;
        extra["cad_reference"]["path"] = json!("not for the proposal port");
        assert!(Observation::from_pick(scope, &extra).is_err());
    }
    #[test]
    fn selected_import_requires_the_bound_floor_and_exact_increment() -> Result<()> {
        let (scope, mut pick) = fixture(true);
        let uid = format!("local-pocket-{}", Uuid::new_v4());
        for k in ["cad_identity", "cad_reference"] {
            pick[k]["version"] = json!("rect-pocket-v1");
            pick[k]["model_uid"] = json!(uid);
        }
        pick["driver"]["value_mm"] = json!(3.25);
        pick["driver"]["dependents"] = json!([]);
        pick["anchor_mm"] = json!([36.5, 23., -3.25]);
        pick["binding"] = json!({"kind":"rect-pocket-v1","input_sha256":"c".repeat(64),
            "chain_sha256":"d".repeat(64),"dims100":[6600,4200,900,2700,1700,1900,1200,325]});
        // A root pick, even with a pending increment question, is not a
        // confirmed candidate from which a final-depth edit may start.
        for pending in [false, true] {
            assert!(Inquiry::new(scope, &pick, "把槽深改到6毫米", pending).is_err());
        }
        let first = Inquiry::new(scope, &pick, "想把选中的凹槽做得更深些", false)?;
        let answer = Inquiry::new(scope, &pick, "4.75 毫米", true)?;
        let body = answer.payload();
        let data = &body["input"];
        assert_eq!(data["driver"]["range_mm"], json!([3.25, 8.]));
        assert_eq!(
            data["selection_id"],
            first.payload()["input"]["selection_id"]
        );
        for private in [
            uid.as_str(),
            "binding",
            "anchor_mm",
            "reference",
            "face-0022",
            &"c".repeat(64),
            &"d".repeat(64),
        ] {
            assert!(!body.to_string().contains(private));
        }
        let mut edit = json!({"decision":{"kind":"edit","selection_id":data["selection_id"],
            "driver_id":"Pocket.Length","op":"add","operand_mm":4.75}});
        assert!(answer.validate(&serde_json::to_vec(&edit)?).is_ok());
        assert!(first.validate(&serde_json::to_vec(&edit)?).is_err());
        let outside = Inquiry::new(scope, &pick, "4.76 mm", true)?;
        let rejected = br#"{"decision":{"kind":"reject","reason":"outside_driver_range"}}"#;
        assert!(outside.validate(rejected).is_ok());
        assert!(answer.validate(rejected).is_err());
        edit["decision"]["operand_mm"] = json!(4.76);
        assert!(outside.validate(&serde_json::to_vec(&edit)?).is_err());
        assert!(answer.validate(&serde_json::to_vec(&edit)?).is_err());
        for (path, value) in [
            ("/driver/value_mm", json!(4.)),
            ("/driver/dependents", json!(["Pocket001"])),
            ("/anchor_mm/2", json!(-3.24)),
            ("/anchor_mm/0", json!(26.99)),
            (
                "/cad_reference/preview_id",
                json!(format!("preview-{}", "e".repeat(64))),
            ),
            ("/binding/dims100/7", json!(400)),
            ("/binding", Value::Null),
        ] {
            let mut bad = pick.clone();
            *bad.pointer_mut(path).unwrap() = value;
            assert!(Inquiry::new(scope, &bad, "2 mm", true).is_err(), "{path}");
        }
        Ok(())
    }

    #[test]
    fn selected_responses_only_discloses_the_minimal_turn_and_checks_exact_number_tokens() {
        for pocket in [true, false] {
            let (scope, pick) = fixture(pocket);
            let question = "请调整这个选区的尺寸";
            let first = Inquiry::new(scope, &pick, question, false).unwrap();
            let follow = Inquiry::new(scope, &pick, "1 毫米", true).unwrap();
            let start = first.payload();
            let end = follow.payload();
            let token = &start["input"]["selection_id"];
            assert_eq!(*token, end["input"]["selection_id"]);
            for payload in [&start, &end] {
                let data = &payload["input"];
                assert_eq!(payload.as_object().unwrap().len(), 2);
                assert!(payload["instructions"].as_str().unwrap().starts_with(RULES));
                assert_eq!(data.as_object().unwrap().len(), 7);
                assert_eq!(data["driver"].as_object().unwrap().len(), 8);
                assert_eq!(data["schema"], "selected-cad-input/v1");
                assert_eq!(data["driver"]["effect_sign"], if pocket { -1 } else { 1 });
                assert_eq!(data["driver"]["ops"], json!(["add"]));
                for k in [
                    "anchor_mm",
                    "attachment_id",
                    "cad_identity",
                    "model_uid",
                    "normal",
                    "project_id",
                    "source_commit_id",
                    "session_id",
                    "preview_id",
                    "dependents",
                    "manifest_sha256",
                    "reference",
                    "private_annotation",
                    "private_commit",
                    "geometry_sha256",
                    "message_id",
                    "path",
                ] {
                    assert!(!payload.to_string().contains(k), "{k}");
                }
            }
            assert_eq!(start["input"]["pending"], Value::Null);
            assert_eq!(end["input"]["pending"], json!(["operand_mm"]));
            assert_eq!(end["input"]["text"], "1 毫米");
            let ask = br#"{"decision":{"kind":"ask","missing":["operand_mm"]}}"#;
            assert!(first.validate(ask).is_ok());
            assert!(follow.validate(ask).is_err());
            let unsupported = br#"{"decision":{"kind":"reject","reason":"unsupported_request"}}"#;
            assert_eq!(
                first.validate(unsupported).err().unwrap().code,
                "unsupported_selected_request"
            );
            let edit = json!({"decision":{"kind":"edit","selection_id":token,
                "driver_id":end["input"]["driver"]["driver_id"],"op":"add","operand_mm":1}});
            let wire = edit.to_string();
            assert!(follow.validate(wire.as_bytes()).is_ok());
            assert!(first.validate(wire.as_bytes()).is_err());
            for raw in [
                "-1",
                "1e0",
                "1.001",
                "1.000",
                "1.0000000000000000001",
                "0.99",
                "0",
                "1.01",
                r#""1""#,
                "true",
                "null",
                r#"1,"operand_mm":1"#,
            ] {
                let altered = wire.replace("\"operand_mm\":1", &format!("\"operand_mm\":{raw}"));
                assert!(follow.validate(altered.as_bytes()).is_err(), "{raw}");
            }
            for (field, value) in [
                ("driver_id", json!("Pocket002.Length")),
                ("selection_id", json!("previous")),
                ("op", json!("set")),
                ("kind", json!("execute")),
                ("script", json!("discard")),
                ("verified", json!(true)),
                ("value", json!(1)),
            ] {
                let mut bad = edit.clone();
                bad["decision"][field] = value;
                assert!(
                    follow.validate(bad.to_string().as_bytes()).is_err(),
                    "{field}"
                );
            }
            for invalid in [
                r#"[{"kind":"ask","missing":["operand_mm"]}]"#,
                r#"{"decision":{"kind":"ask","missing":["operand_mm"]},"other":0}"#,
                r#"{"decision":{"kind":"ask","missing":["operand_mm"]},"decision":{"kind":"ask","missing":["operand_mm"]}}"#,
                r#"{"decision":{"kind":"ask","kind":"ask","missing":["operand_mm"]}}"#,
                r#"{"decision":{"kind":"ask","missing":[{"operand_mm":null}]}}"#,
                r#"{"decision":{"kind":"ask","missing":["operand_mm"],"extra":1}}"#,
                r#"{"decision":{"kind":"reject","reason":"outside_driver_range"}}"#,
                r#"{"decision":{"kind":"edit","operand_mm":1}}"#,
            ] {
                assert!(first.validate(invalid.as_bytes()).is_err(), "{invalid}");
            }
            let outside = br#"{"decision":{"kind":"reject","reason":"outside_driver_range"}}"#;
            assert!(follow.validate(outside).is_err());
            assert!(
                Inquiry::new(scope, &pick, "2.01 mm", true)
                    .unwrap()
                    .validate(outside)
                    .is_ok()
            );
            assert!(Inquiry::new(scope, &pick, "3 mm", false).is_err());
            assert!(Inquiry::new(scope, &pick, &"x".repeat(513), false).is_err());
            for bad in [
                "取消", "1e0 mm", "+1mm", "-1 mm", "0 mm", "0.1 cm", "1 或 2", "1.001mm",
            ] {
                assert!(Inquiry::new(scope, &pick, bad, true).is_err(), "{bad}");
            }
        }
    }

    #[tokio::test]
    async fn selected_responses_lost_receipt_survives_reconfiguration_and_clear() -> Result<()> {
        use super::super::{Prepared, claim};
        use crate::{
            conversation::{MessageInput, save_projected_trial, send_trial},
            provider::selected::{
                Call, check_question,
                tests::{ask, configure, dedicated},
            },
            store::source_parameter_tests::declared_archive,
        };
        use rusqlite::params;
        use std::sync::{Arc, atomic::AtomicBool};

        let (_dir, store, sid, pid) = declared_archive(false);
        let store = Arc::new(store);
        let project = Uuid::new_v4().to_string();
        let (commit, manifest) = {
            let mut db = store.connection()?;
            let tx = db.transaction()?;
            tx.execute(
                "INSERT INTO projects(project_id,name,default_session_id,start)
                    VALUES (?1,'fixture',?2,'{}')",
                params![project, sid],
            )?;
            tx.execute(
                "INSERT INTO project_sessions(project_id,session_id,submission_id)
                    VALUES (?1,?2,'fixture')",
                params![project, sid],
            )?;
            tx.commit()?;
            let commit = crate::source_git::source_commit(&db, &pid)?.unwrap();
            let manifest: String = db.query_row(
                "SELECT manifest_sha256 FROM preview_snapshots WHERE preview_id=?1",
                [&pid],
                |r| r.get(0),
            )?;
            (commit, manifest)
        };
        let (_, mut pick) = fixture(true);
        pick["session_id"] = json!(sid);
        pick["source_context"] = json!({"base_preview_id":pid,"source_commit_id":commit,
                                         "expected_input_revision":1});
        pick["manifest_sha256"] = json!(manifest);
        pick["reference"]["preview_id"] = json!(pid);
        let text = "想把选中的凹槽做得更深些";
        let body = |id: &str| {
            json!({"text":text,"submission_id":id,"source_context":pick["source_context"],
            "pcb_trial":{"project_id":project,"manifest_sha256":manifest},
            "attachments":[{"id":pick["attachment_id"],"preview_id":pid,"source":{
                "kind":"annotation","annotation_id":pick["attachment_id"],"view":{"point":[0,0,-14.99]}}}]})
        };
        let attachment = json!({"id":pick["attachment_id"],"preview_id":pid,
            "source":{"kind":"annotation","annotation":{"reference":pick["reference"]}}});
        let (provider, mut headers) = dedicated();
        let mut calls = Vec::new();
        let mut lost: Option<(Value, Value, axum::http::HeaderMap, String)> = None;
        for endpoint in ["a", "b"] {
            configure(&provider, &mut headers, Some(endpoint)).await;
            let selection = provider.for_trial(&headers)?;
            if let Some((ref original, ref receipt, ref original_headers, ref question)) = lost {
                // Replaying before verifying settings or projecting must work even
                // with neither a live private host nor a CAD worker.
                let recovered = send_trial(
                    store.clone(),
                    None,
                    sid.clone(),
                    serde_json::from_value(original.clone())?,
                    None,
                    Some(provider.clone()),
                    original_headers.clone(),
                )
                .await?;
                assert_eq!(recovered, (false, receipt.clone()));
                assert_eq!(
                    check_question(
                        &*store.connection()?,
                        &sid,
                        Some(question),
                        Some(&selection.generation())
                    )
                    .unwrap_err()
                    .code,
                    "provider_changed"
                );
                assert_eq!(calls, ["https://127.0.0.1/a/v1"]);
            }
            let id = Uuid::new_v4().to_string();
            let input: MessageInput = serde_json::from_value(body(&id))?;
            let request = Uuid::new_v4().to_string();
            let mut trial = Prepared {
                inspection: pick.clone(),
                online: Arc::new(AtomicBool::new(true)),
                request: request.clone(),
                proposal: None,
            };
            let call = Call::new(
                selection,
                &sid,
                &id,
                &request,
                &hash(&serde_json::to_vec(&input)?),
            );
            let inquiry =
                trial.reserve(&store, &sid, input.pcb_trial.as_ref().unwrap(), text, &call)?;
            let raw = ask(&call, &inquiry.payload(), &mut calls).await;
            trial.proposal = Some(inquiry.validate(&raw)?);
            let receipt =
                save_projected_trial(&store, &sid, input, attachment.clone(), trial, &call)?;
            assert_eq!(receipt["pcb_trial"]["request_id"], request);
            assert!(claim(&store, &project, &request)?.is_none());
            lost.get_or_insert((body(&id), receipt, headers.clone(), request));
        }
        configure(&provider, &mut headers, None).await;
        assert_eq!(
            provider.for_trial(&headers).err().unwrap().code,
            "provider_off"
        );
        let (original, receipt, original_headers, _) = lost.unwrap();
        let recovered = send_trial(
            store.clone(),
            None,
            sid,
            serde_json::from_value(original)?,
            None,
            Some(provider),
            original_headers,
        )
        .await?;
        assert_eq!(recovered, (false, receipt));
        assert_eq!(calls, ["https://127.0.0.1/a/v1", "https://127.0.0.1/b/v1"]);
        let n: i64 = store.connection()?.query_row(
            "SELECT count(*) FROM selected_provider_calls WHERE outcome='committed'",
            [],
            |r| r.get(0),
        )?;
        assert_eq!(n, 2);
        Ok(())
    }
}
