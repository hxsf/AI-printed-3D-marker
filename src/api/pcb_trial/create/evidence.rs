//! Independent text evidence for one centered, axis-aligned blind pocket.
//! Consume the entire command. A number has meaning only under a label in
//! its stock/pocket clause or as the one quantity a bound question requested.
use super::{Binding, KIND, Result, agent, bridge};
pub(super) use crate::rect_pocket::dimensions::Dimensions;
use crate::rect_pocket::dimensions::{FIELDS, hundredths, unsupported};
use serde::Deserialize;
use serde_json::{Value, json, value::RawValue};
use std::collections::BTreeMap;

impl Dimensions {
    pub(super) fn ask(self, request: &str, target: &super::Target) -> Result<Value> {
        let labels = self
            .missing()
            .into_iter()
            .map(|i| FIELDS[i].1)
            .collect::<Vec<_>>();
        if labels.is_empty() {
            return Err(super::stale());
        }
        Ok(json!({
            "status": "pocket_create", "action": "ask", "request_id": request,
            "project_id": target.project_id, "reply_to": target.reply_to, "missing": self.pending(),
            "question": format!("请补充{}（毫米）。", labels.join("、")),
        }))
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) struct Inquiry {
    prior: Option<Dimensions>,
    pub dimensions: Dimensions,
}

impl Inquiry {
    pub fn new(text: &str, prior: Option<Dimensions>) -> Result<Self> {
        let dimensions = Dimensions::parse(text, prior)?;
        Ok(Self { prior, dimensions })
    }

    pub fn payload(self, text: &str) -> Value {
        let mut known = json!({});
        if let Some(previous) = self.prior {
            for (i, value) in previous.0.into_iter().enumerate() {
                if let Some(n) = value {
                    known[FIELDS[i].0] = if n % 100 == 0 {
                        json!(n / 100)
                    } else {
                        json!(n as f64 / 100.)
                    };
                }
            }
        }
        json!({
            "instructions": KIND,
            "input": {
                "schema": "rect-pocket-create-input/v1", "text": text,
                "known_mm": known, "pending": self.prior.map(Dimensions::pending).unwrap_or_default(),
            },
        })
    }

    pub fn validate(self, bytes: &[u8]) -> Result<Option<Binding>> {
        if bytes.len() > 4096 {
            return Err(agent::invalid());
        }
        // First reject duplicate members, even in nested dictionaries. Read
        // each number from its original token below, not the parsed Value.
        let raw = bridge::evidence(bytes).map_err(|_| agent::invalid())?;
        if raw == json!({"decision":{"kind":"reject","reason":"unsupported_request"}}) {
            return Err(unsupported());
        }
        let Some(binding) = self.dimensions.binding()? else {
            let pending = self.dimensions.pending();
            let missing = raw["decision"]["missing"]
                .as_array()
                .ok_or_else(agent::invalid)?;
            if missing.len() != pending.len()
                || !pending.iter().all(|name| missing.iter().any(|m| m == name))
                || raw != json!({"decision":{"kind":"ask","missing":missing}})
            {
                return Err(agent::invalid());
            }
            return Ok(None);
        };
        #[derive(Deserialize)]
        #[serde(deny_unknown_fields)]
        struct Output {
            decision: Create,
        }
        #[derive(Deserialize)]
        #[serde(deny_unknown_fields)]
        struct Create {
            kind: String,
            dimensions: BTreeMap<String, Box<RawValue>>,
        }
        if !raw.is_object() || !raw["decision"].is_object() {
            return Err(agent::invalid());
        }
        let decision = serde_json::from_slice::<Output>(bytes)
            .map_err(|_| agent::invalid())?
            .decision;
        if decision.kind != "create" || decision.dimensions.len() != FIELDS.len() {
            return Err(agent::invalid());
        }
        for (i, (name, _)) in FIELDS.iter().enumerate() {
            let token = decision.dimensions.get(*name).ok_or_else(agent::invalid)?;
            if hundredths(token.get()) != self.dimensions.0[i] {
                return Err(agent::invalid());
            }
        }
        Ok(Some(binding))
    }
}
