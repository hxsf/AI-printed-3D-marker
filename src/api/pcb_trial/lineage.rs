//! Geometric ancestry is independent of conversation order. Never select a
//! candidate by endpoint, matching BREP, face ordinal or recency.
use super::{
    Target, Trial, continuation, history,
    intent::{Intent, Missing},
    load, parent, rect, stale,
};
use crate::{snapshot::hash, store::Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Deserializer, Serialize};
use serde_json::{Value, json};

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(super) enum Origin {
    Candidate {
        request_id: String,
        candidate_id: String,
        manifest_sha256: String,
    },
}

fn required_origin<'de, D: Deserializer<'de>>(
    d: D,
) -> std::result::Result<Option<Origin>, D::Error> {
    Origin::deserialize(d).map(Some)
}

// Preserve the exact legacy serialization order when origin is absent. An
// explicit null or a malformed origin must not silently pick the formal root.
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Submission {
    #[serde(flatten)]
    pub(super) target: Target,
    #[serde(
        default,
        skip_serializing_if = "Option::is_none",
        deserialize_with = "required_origin"
    )]
    pub(super) origin: Option<Origin>,
}
impl From<&Target> for Submission {
    fn from(target: &Target) -> Self {
        Self {
            target: target.clone(),
            origin: None,
        }
    }
}

impl Submission {
    pub(crate) fn inherits_pick(&self) -> bool {
        self.origin.is_some() || self.target.reply_to.is_some()
    }

    pub(super) fn resolve(
        &self,
        conn: &Connection,
        sid: &str,
        context: &Value,
        before: Option<i64>,
    ) -> Result<Binding> {
        let target = &self.target;
        let mut prior = parent(conn, sid, target, context, before)?;
        let origin = if let Some(previous) = &prior {
            // Only a pending answer can inherit a pick. BoardX corrections
            // to the total still refer to the formal root.
            let inherited = if previous.status == "awaiting_input" {
                let request = target.reply_to.as_deref().ok_or_else(stale)?;
                Edge::recorded(conn, request, previous)?.origin()
            } else {
                None
            };
            if rect::dynamic(&previous.inspection) {
                // No inference between a root question (no origin) and a
                // candidate question (explicit P). Both must still be pending.
                if previous.status != "awaiting_input"
                    || previous.reply_to.is_some()
                    || self.origin != inherited
                {
                    return Err(stale());
                }
            } else if self.origin.is_some() && self.origin != inherited {
                return Err(stale());
            }
            inherited
        } else {
            self.origin.clone()
        };
        // parent() already restored H and its entire geometric ancestry in
        // this snapshot. Reuse the selected parent only after exact matching.
        if let Some(continuation) = prior.as_mut().and_then(|h| h.continuation.take()) {
            if origin.as_ref() != Some(&continuation.origin) {
                return Err(stale());
            }
            return Ok(Binding {
                continuation: Some(continuation),
                prior,
                candidate: None,
                origin,
            });
        }
        let candidate = origin
            .as_ref()
            .map(|o| {
                o.resolve(
                    conn,
                    &target.project_id,
                    sid,
                    context,
                    &target.manifest_sha256,
                )
            })
            .transpose()?;
        if let (Some(prev), Some(source)) = (&prior, &candidate)
            && prev.inspection != source.inspection
        {
            return Err(stale());
        }
        let continuation = match (&candidate, &origin) {
            (Some(source), Some(origin)) if rect::dynamic(&source.inspection) => {
                if before.is_some_and(|id| source.id >= id) {
                    return Err(stale());
                }
                Some(continuation::Parent::verify(
                    conn,
                    &target.project_id,
                    origin,
                    source,
                )?)
            }
            _ => None,
        };
        Ok(Binding {
            continuation,
            prior,
            candidate,
            origin,
        })
    }
}

pub(super) struct Binding {
    pub(super) prior: Option<Trial>,
    pub(super) continuation: Option<continuation::Parent>,
    candidate: Option<Trial>,
    origin: Option<Origin>,
}

impl Binding {
    pub(super) fn inspection(&self) -> Option<&Value> {
        self.prior
            .as_ref()
            .or(self.candidate.as_ref())
            .map(|t| &t.inspection)
    }

    pub(super) fn parse(&self, inspection: &Value, text: &str) -> Result<Intent> {
        let previous = self.prior.as_ref().map(|t| t.intent);
        if super::pocket(inspection) || previous.is_some_and(|p| p.selected.is_some()) {
            return Err(stale());
        }
        if super::r1(inspection) {
            if self.origin.is_some() {
                return Err(stale());
            }
            return Intent::height(previous, text);
        }
        if self.origin.is_some() {
            return Intent::parse_candidate(previous, text);
        }
        let (intent, correction) = Intent::parse(previous, text)?;
        if !correction
            && self
                .prior
                .as_ref()
                .is_some_and(|t| t.status != "awaiting_input")
        {
            return Err(stale());
        }
        Ok(intent)
    }

    pub(super) fn freeze(&self, inspection: &Value, intent: Intent) -> Result<Edge> {
        if let Some(parent) = &self.continuation {
            return Edge::continued(inspection, intent, parent);
        }
        Edge::plan(
            inspection,
            intent,
            self.origin.as_ref(),
            self.candidate.as_ref(),
        )
    }
}

impl Origin {
    pub(super) fn resolve(
        &self,
        conn: &Connection,
        project: &str,
        sid: &str,
        context: &Value,
        manifest: &str,
    ) -> Result<Trial> {
        let Self::Candidate {
            request_id,
            candidate_id,
            manifest_sha256,
        } = self;
        // Dynamic candidates require their own verified direct parent before
        // candidate() can validate their dimensions and immutable identity.
        let t = load(conn, project, request_id)
            .map_err(|e| if e.status == 404 { stale() } else { e })?;
        if t.sid != sid
            || (super::pocket(&t.inspection) && !rect::dynamic(&t.inspection))
            || super::r1(&t.inspection)
            || t.inspection["source_context"] != *context
            || t.inspection["manifest_sha256"] != manifest
            || t.inspection["session_id"] != sid
        {
            return Err(stale());
        }
        let item = history::candidate(&t, request_id)?;
        if item["candidate_id"] != *candidate_id || item["manifest_sha256"] != *manifest_sha256 {
            return Err(stale());
        }
        // Imported pockets are fully checked by Parent::verify, including
        // their own selection receipt, retained native bytes and floor.
        if !rect::dynamic(&t.inspection) {
            history::verify_registered(conn, project, &t, request_id, item)?;
        }
        Ok(t)
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(super) enum Operation {
    Set,
    Add,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(super) enum Rejection {
    OutsideDriverRange,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(super) enum Decision {
    Ask {
        missing: Vec<Missing>,
    },
    Edit {
        selection_id: String,
        driver_id: String,
        op: Operation,
        operand_mm: f64,
    },
    Reject {
        reason: Rejection,
    },
}

#[derive(Clone, Debug, PartialEq, Serialize)]
pub(super) struct Edge {
    root_id: String,
    parent_id: String,
    #[serde(skip)]
    parent_request_id: Option<String>,
    #[serde(skip)]
    parent_manifest_sha256: String,
    before_mm: f64,
    step_mm: Option<f64>,
    after_mm: Option<f64>,
    total_mm: Option<f64>,
    #[serde(skip)]
    pub(super) decision: Decision,
}

fn mm(value: f64) -> Result<f64> {
    let rounded = (value * 100.).round() / 100.;
    if value.is_finite() && rounded == value {
        Ok(rounded)
    } else {
        Err(stale())
    }
}

fn string(v: &Value) -> Result<String> {
    v.as_str().map(str::to_owned).ok_or_else(stale)
}

impl Edge {
    fn origin(&self) -> Option<Origin> {
        self.parent_request_id.as_ref().map(|id| Origin::Candidate {
            request_id: id.clone(),
            candidate_id: self.parent_id.clone(),
            manifest_sha256: self.parent_manifest_sha256.clone(),
        })
    }

    fn continued(pick: &Value, intent: Intent, parent: &continuation::Parent) -> Result<Self> {
        let Origin::Candidate {
            request_id,
            candidate_id,
            manifest_sha256,
        } = &parent.origin;
        let b = rect::Binding::read(&pick["binding"])?;
        let decision = super::agent::expected_continuation(pick, intent, parent)?;
        let step = match &decision {
            Decision::Ask { missing } if missing == &[Missing::OperandMm] => None,
            Decision::Edit { operand_mm, .. } => Some(*operand_mm),
            _ => return Err(stale()),
        };
        let after100 = step
            .map(rect::units)
            .transpose()?
            .map(|n| parent.before100 + n);
        let maximum = b.dims100[2] - 100;
        if parent.before100 <= b.dims100[7]
            || parent.before100 >= maximum
            || after100.is_some_and(|v| v > maximum)
        {
            return Err(stale());
        }
        Ok(Self {
            root_id: string(&pick["source_context"]["base_preview_id"])?,
            parent_id: candidate_id.clone(),
            parent_request_id: Some(request_id.clone()),
            parent_manifest_sha256: manifest_sha256.clone(),
            before_mm: parent.depth(),
            step_mm: step,
            after_mm: after100.map(|n| n as f64 / 100.),
            total_mm: after100.map(|n| (n - b.dims100[7]) as f64 / 100.),
            decision,
        })
    }

    fn plan(
        inspection: &Value,
        intent: Intent,
        origin: Option<&Origin>,
        source: Option<&Trial>,
    ) -> Result<Self> {
        let root_id = string(&inspection["source_context"]["base_preview_id"])?;
        let initial = inspection["driver"]["value_mm"]
            .as_f64()
            .ok_or_else(stale)?;
        if intent.selected.is_some() {
            if origin.is_some() || source.is_some() || intent.raise_left {
                return Err(stale());
            }
            let decision = super::agent::expected(inspection, intent)?;
            let step = match decision {
                Decision::Edit { operand_mm, .. } => Some(operand_mm),
                _ => None,
            };
            let after_mm = if rect::dynamic(inspection) {
                let binding = rect::Binding::read(&inspection["binding"])?;
                if initial != binding.depth() {
                    return Err(stale());
                }
                step.map(|s| rect::units(s).map(|n| (binding.dims100[7] + n) as f64 / 100.))
                    .transpose()?
            } else {
                step.map(|s| ((initial + s) * 100.).round() / 100.)
            };
            return Ok(Self {
                parent_id: root_id.clone(),
                root_id,
                parent_request_id: None,
                parent_manifest_sha256: string(&inspection["manifest_sha256"])?,
                before_mm: initial,
                step_mm: step,
                after_mm,
                total_mm: step,
                decision,
            });
        }
        if super::pocket(inspection)
            || intent.raise_left != super::r1(inspection)
            || (intent.raise_left && (initial != 10. || origin.is_some()))
            || (!intent.raise_left && initial != 20.)
        {
            return Err(stale());
        }
        let (request, parent_id, manifest, before_mm) = match (origin, source) {
            (None, None) => (
                None,
                root_id.clone(),
                string(&inspection["manifest_sha256"])?,
                initial,
            ),
            (
                Some(Origin::Candidate {
                    request_id,
                    candidate_id,
                    manifest_sha256,
                }),
                Some(t),
            ) => {
                if t.inspection != *inspection {
                    return Err(stale());
                }
                let candidate = history::candidate(t, request_id)?;
                if candidate["candidate_id"] != *candidate_id
                    || candidate["manifest_sha256"] != *manifest_sha256
                {
                    return Err(stale());
                }
                let before = mm(candidate["after_mm"].as_f64().ok_or_else(stale)?)?;
                (
                    Some(request_id.clone()),
                    candidate_id.clone(),
                    manifest_sha256.clone(),
                    before,
                )
            }
            _ => return Err(stale()),
        };
        let missing = intent.missing_fields();
        let ready = missing.is_empty();
        let mut edge = Self {
            root_id,
            parent_id,
            parent_request_id: request,
            parent_manifest_sha256: manifest,
            before_mm,
            step_mm: None,
            after_mm: None,
            total_mm: None,
            decision: Decision::Ask { missing },
        };
        if ready {
            let distance = mm(intent.magnitude_mm().ok_or_else(stale)?)?;
            let selection_id = hash(&serde_json::to_vec(&(inspection, origin))?);
            if intent.raise_left {
                // Height is an increment from the selected native 10 mm
                // pillar. There is no PCB frame or harness on this fixture.
                if distance <= 0. {
                    return Err(stale());
                }
                if distance > 1. {
                    edge.decision = Decision::Reject {
                        reason: Rejection::OutsideDriverRange,
                    };
                } else {
                    edge.step_mm = Some(distance);
                    edge.after_mm = Some(((initial + distance) * 100.).round() / 100.);
                    edge.total_mm = Some(distance);
                    edge.decision = Decision::Edit {
                        selection_id,
                        driver_id: "Left.Height".into(),
                        op: Operation::Add,
                        operand_mm: distance,
                    };
                }
                return Ok(edge);
            }
            let (op, operand_mm) = if origin.is_some() {
                (Operation::Add, -distance)
            } else {
                (Operation::Set, ((initial - distance) * 100.).round() / 100.)
            };
            let proposed = Decision::Edit {
                selection_id: selection_id.clone(),
                driver_id: "Layout.BoardX".to_owned(),
                op,
                operand_mm,
            };
            edge.apply(&selection_id, distance, proposed)?;
        }
        Ok(edge)
    }

    // This is the decision boundary for the public BoardX driver.
    // A model cannot supply a new coordinate frame, old value or selection.
    fn apply(&mut self, selection: &str, distance: f64, proposed: Decision) -> Result<()> {
        let Decision::Edit {
            selection_id,
            driver_id,
            op,
            operand_mm,
        } = &proposed
        else {
            return Err(stale());
        };
        if selection_id != selection
            || driver_id != "Layout.BoardX"
            || (*op == Operation::Add) != self.parent_request_id.is_some()
        {
            return Err(stale());
        }
        let operand = mm(*operand_mm)?;
        let old = (mm(self.before_mm)? * 100.).round();
        let amount = (operand * 100.).round();
        let next = match op {
            Operation::Set => amount,
            Operation::Add => old + amount,
        };
        if !(1200.0..=2000.0).contains(&old)
            || (self.parent_request_id.is_none() && old != 2000.)
            || next != old - (mm(distance)? * 100.).round()
            || next >= old
        {
            return Err(stale());
        }
        if !(1200.0..=2000.0).contains(&next) {
            self.decision = Decision::Reject {
                reason: Rejection::OutsideDriverRange,
            };
            return Ok(());
        }
        self.step_mm = Some((next - old) / 100.);
        self.after_mm = Some(next / 100.);
        self.total_mm = Some((next - 2000.) / 100.);
        self.decision = proposed;
        Ok(())
    }

    pub(super) fn state(&self) -> (&'static str, Option<String>) {
        match &self.decision {
            Decision::Ask { .. } => ("awaiting_input", None),
            Decision::Edit { .. } => ("queued", None),
            Decision::Reject { reason } => ("rejected", Some(json!({"reason":reason}).to_string())),
        }
    }

    pub(super) fn save(&self, conn: &Connection, request: &str, inspection: &Value) -> Result<()> {
        if rect::dynamic(inspection) {
            let b = rect::Binding::read(&inspection["binding"])?;
            if self.parent_request_id.is_none()
                && (self.before_mm != b.depth()
                    || self.parent_id != self.root_id
                    || self.total_mm != self.step_mm)
            {
                return Err(stale());
            }
            conn.execute(
                "INSERT INTO rect_pocket_lineage(request_id,root_id,root_manifest_sha256,before100,maximum100,step100,after100,decision)
                 VALUES (?1,?2,?3,?4,?5,?6,?7,?8)",
                 params![request,self.root_id,inspection["manifest_sha256"].as_str(),rect::units(self.before_mm)?,b.dims100[2]-100,
                    self.step_mm.map(rect::units).transpose()?,self.after_mm.map(rect::units).transpose()?,
                    serde_json::to_string(&self.decision)?])?;
            return Ok(());
        }
        if super::r1(inspection) || super::pocket(inspection) {
            let pocket = super::pocket(inspection);
            if self.before_mm != (if pocket { 15. } else { 10. })
                || self.parent_request_id.is_some()
                || self.parent_id != self.root_id
                || self.total_mm != self.step_mm
            {
                return Err(stale());
            }
            let query = if pocket {
                "INSERT INTO pocket_trial_lineage(request_id,root_id,root_manifest_sha256,step_mm,after_mm,decision)
                 VALUES (?1,?2,?3,?4,?5,?6)"
            } else {
                "INSERT INTO r1_trial_lineage(request_id,root_id,root_manifest_sha256,step_mm,after_mm,decision)
                 VALUES (?1,?2,?3,?4,?5,?6)"
            };
            conn.execute(
                query,
                params![
                    request,
                    self.root_id,
                    self.parent_manifest_sha256,
                    self.step_mm,
                    self.after_mm,
                    serde_json::to_string(&self.decision)?
                ],
            )?;
            return Ok(());
        }
        conn.execute(
            "INSERT INTO pcb_trial_lineage(request_id,root_id,parent_request_id,parent_id,
            parent_manifest_sha256,before_mm,step_mm,after_mm,total_mm,decision)
            VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10)",
            params![
                request,
                self.root_id,
                self.parent_request_id,
                self.parent_id,
                self.parent_manifest_sha256,
                self.before_mm,
                self.step_mm,
                self.after_mm,
                self.total_mm,
                serde_json::to_string(&self.decision)?
            ],
        )?;
        Ok(())
    }

    fn read(conn: &Connection, request: &str, inspection: &Value) -> Result<Option<Self>> {
        let query = if rect::dynamic(inspection) {
            "SELECT l.root_id,coalesce(p.parent_id,l.root_id),p.parent_request_id,
              coalesce(p.parent_manifest_sha256,l.root_manifest_sha256),
              l.before100/100.0,l.step100/100.0,l.after100/100.0,
              (l.after100-json_extract(i.registration,'$.binding.dims100[7]'))/100.0,l.decision
             FROM rect_pocket_lineage l JOIN selected_imports i ON i.root_id=l.root_id
             LEFT JOIN rect_pocket_parents p ON p.request_id=l.request_id
             WHERE l.request_id=?1 AND i.state='ready'
             AND (p.request_id IS NOT NULL OR l.before100=json_extract(i.registration,'$.binding.dims100[7]'))
             AND l.maximum100=json_extract(i.registration,'$.binding.dims100[2]')-100
             AND l.root_manifest_sha256=json_extract(i.registration,'$.version.manifest_sha256')"
        } else if super::pocket(inspection) {
            "SELECT root_id,root_id,NULL,root_manifest_sha256,15.0,step_mm,after_mm,step_mm,decision
             FROM pocket_trial_lineage WHERE request_id=?1"
        } else if super::r1(inspection) {
            "SELECT root_id,root_id,NULL,root_manifest_sha256,10.0,step_mm,after_mm,step_mm,decision
             FROM r1_trial_lineage WHERE request_id=?1"
        } else {
            "SELECT root_id,parent_id,parent_request_id,parent_manifest_sha256,
                    before_mm,step_mm,after_mm,total_mm,decision
             FROM pcb_trial_lineage WHERE request_id=?1"
        };
        let row = conn
            .query_row(query, [request], |r| {
                let raw: String = r.get(8)?;
                let decision = serde_json::from_str(&raw).map_err(|e| {
                    rusqlite::Error::FromSqlConversionFailure(
                        8,
                        rusqlite::types::Type::Text,
                        Box::new(e),
                    )
                })?;
                Ok(Self {
                    root_id: r.get(0)?,
                    parent_id: r.get(1)?,
                    parent_request_id: r.get(2)?,
                    parent_manifest_sha256: r.get(3)?,
                    before_mm: r.get(4)?,
                    step_mm: r.get(5)?,
                    after_mm: r.get(6)?,
                    total_mm: r.get(7)?,
                    decision,
                })
            })
            .optional()
            .map_err(|err| match err {
                rusqlite::Error::FromSqlConversionFailure(8, ..) if rect::dynamic(inspection) => {
                    stale()
                }
                other => other.into(),
            })?;
        Ok(row)
    }

    // A pre-lineage row can only describe an edit from its saved root. Do
    // not reinterpret an unlinked branch as a legacy request.
    fn recorded(conn: &Connection, request: &str, trial: &Trial) -> Result<Self> {
        if let Some(edge) = Self::read(conn, request, &trial.inspection)? {
            if rect::dynamic(&trial.inspection) {
                let expected = match &trial.continuation {
                    Some(parent) => Self::continued(&trial.inspection, trial.intent, parent)?,
                    None => Self::plan(&trial.inspection, trial.intent, None, None)?,
                };
                if edge != expected {
                    return Err(stale());
                }
            }
            return Ok(edge);
        }
        if super::r1(&trial.inspection)
            || super::pocket(&trial.inspection)
            || trial.inspection["message_id"] != trial.root
        {
            return Err(stale());
        }
        Self::plan(&trial.inspection, trial.intent, None, None)
    }

    pub(super) fn verify_question(
        conn: &Connection,
        request: &str,
        trial: &Trial,
        parent: Option<&continuation::Parent>,
    ) -> Result<()> {
        let expected = match parent {
            Some(p) => Self::continued(&trial.inspection, trial.intent, p)?,
            None => Self::plan(&trial.inspection, trial.intent, None, None)?,
        };
        if !matches!(expected.decision, Decision::Ask { .. })
            || Self::read(conn, request, &trial.inspection)? != Some(expected)
        {
            return Err(stale());
        }
        Ok(())
    }

    // Verify one immediate immutable edge, including the direct parent's
    // actual identity. Equal BREP hashes or equal endpoints are insufficient.
    pub(super) fn verify_registration(
        conn: &Connection,
        project: &str,
        request: &str,
        trial: &Trial,
        item: &Value,
    ) -> Result<()> {
        let edge = Self::recorded(conn, request, trial)?;
        if let Some(parent) = &trial.continuation {
            if item["before_mm"].as_f64() != Some(edge.before_mm)
                || item["after_mm"].as_f64() != edge.after_mm
                || item["parent"]["identity"] != parent.version()["identity"]
                || item["parent"]["manifest_sha256"] != parent.version()["manifest_sha256"]
            {
                return Err(stale());
            }
            return Ok(());
        }
        let origin = edge.origin();
        let source = edge
            .parent_request_id
            .as_ref()
            .map(|id| load(conn, project, id))
            .transpose()?;
        let parent_identity = match &source {
            Some(t) => {
                if t.sid != trial.sid || t.id >= trial.id {
                    return Err(stale());
                }
                &history::candidate(t, edge.parent_request_id.as_deref().ok_or_else(stale)?)?["identity"]
            }
            None => &trial.inspection["cad_identity"],
        };
        let expected = Self::plan(
            &trial.inspection,
            trial.intent,
            origin.as_ref(),
            source.as_ref(),
        )?;
        if edge != expected
            || !matches!(edge.decision, Decision::Edit { .. })
            || item["before_mm"].as_f64() != Some(edge.before_mm)
            || item["after_mm"].as_f64() != edge.after_mm
            || item["parent"]["manifest_sha256"] != edge.parent_manifest_sha256
            || item["parent"]["identity"] != *parent_identity
        {
            return Err(stale());
        }
        Ok(())
    }

    pub(super) fn decorate(
        conn: &Connection,
        request: &str,
        trial: &Trial,
        view: &mut Value,
    ) -> Result<()> {
        let edge = Self::recorded(conn, request, trial)?;
        if let Some(origin) = edge.origin() {
            view["origin"] = json!(origin);
        }
        view["lineage"] = json!(edge);
        view["decision"] = json!(edge.decision);
        Ok(())
    }

    pub(super) fn job(
        conn: &Connection,
        project: &str,
        request: &str,
        trial: &Trial,
    ) -> Result<Value> {
        let inspection = &trial.inspection;
        if let Some(parent) = &trial.continuation {
            // load() already checked the current message and (for replies)
            // the exact historical question against this same parent.
            let edge = Self::recorded(conn, request, trial)?;
            if !matches!(edge.decision, Decision::Edit { .. }) {
                return Err(stale());
            }
            return Ok(
                json!({"kind":continuation::KIND,"project_id":project,"request_id":request,
                "inspection":inspection,"origin":parent.origin,"expected_old_mm":edge.before_mm,
                "decision":edge.decision,"lineage":edge,"parent_archive":parent.archive}),
            );
        }
        if let Some(scope) = trial.intent.selected {
            // The consumed question is no longer awaiting input. Match its
            // immutable intent and UUID, not a mutable status or just the face.
            let (submission, text, original): (String, String, String) = conn
                .query_row(
                    "SELECT a.submission_id,b.text,q.intent FROM pcb_trials q
                 JOIN conversation_messages a ON a.id=q.message_id
                 JOIN conversation_messages b ON b.session_id=a.session_id
                 WHERE q.message_id=?1 AND q.request_id=?2 AND q.reply_to IS NULL
                   AND a.session_id=?3 AND b.id=?4",
                    params![trial.root, trial.reply_to, trial.sid, trial.id],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
                )
                .optional()?
                .ok_or_else(stale)?;
            if inspection["message_id"] != trial.root
                || scope != super::agent::Scope::new(project, &submission)?
                || serde_json::from_str::<Intent>(&original)? != Intent::increment(scope, None)
                || !super::adjacent(conn, &trial.sid, trial.root, Some(trial.id))?
            {
                return Err(stale());
            }
            scope.check(trial.intent, &text, true)?;
        }
        let mut job = trial.intent.job(request, inspection)?;
        let edge = Self::recorded(conn, request, trial)?;
        let origin = edge.origin();
        let source = origin
            .as_ref()
            .map(|o| {
                o.resolve(
                    conn,
                    project,
                    &trial.sid,
                    &inspection["source_context"],
                    inspection["manifest_sha256"].as_str().ok_or_else(stale)?,
                )
            })
            .transpose()?;
        let expected = Self::plan(inspection, trial.intent, origin.as_ref(), source.as_ref())?;
        if edge != expected || !matches!(edge.decision, Decision::Edit { .. }) {
            return Err(stale());
        }
        job["lineage"] = json!(edge);
        job["decision"] = json!(edge.decision);
        if let Some(origin) = origin {
            job["origin"] = json!(origin);
            job["expected_old_mm"] = json!(edge.before_mm);
            job["delta_x_mm"] = json!(edge.step_mm);
        }
        Ok(job)
    }
}

// For the public message receipt, keep the selected annotation's actual
// message ID. A new branch starts a separate conversation chain in SQLite.
pub(crate) fn decorate_receipt(conn: &Connection, record: &mut Value) -> Result<()> {
    let Some(id) = record["pcb_trial"]["request_id"].as_str() else {
        return Ok(());
    };
    let (root, origin, reply) = conn.query_row(
        "SELECT json_extract(t.inspection,'$.message_id'),coalesce(p.parent_request_id,l.parent_request_id),
                coalesce(p.parent_id,l.parent_id),coalesce(p.parent_manifest_sha256,l.parent_manifest_sha256),
                CASE WHEN p.request_id IS NOT NULL THEN t.reply_to END
         FROM pcb_trials t LEFT JOIN pcb_trial_lineage l ON l.request_id=t.request_id
         LEFT JOIN rect_pocket_parents p ON p.request_id=t.request_id WHERE t.request_id=?1",
        [id],
        |row| {
            let origin = if let Some(request_id) = row.get(1)? {
                Some(Origin::Candidate {
                    request_id,
                    candidate_id: row.get(2)?,
                    manifest_sha256: row.get(3)?,
                })
            } else {
                None
            };
            Ok((row.get::<_, i64>(0)?, origin, row.get::<_, Option<String>>(4)?))
        },
    )?;
    if let Some(origin) = origin {
        record["pcb_trial"]["origin"] = json!(origin);
    }
    if let Some(reply) = reply {
        record["pcb_trial"]["reply_to"] = json!(reply);
    }
    record["pcb_trial"]["root_message_id"] = json!(root);
    Ok(())
}

pub(super) fn expected_parent(
    conn: &Connection,
    project: &str,
    trial: &Trial,
    job: &Value,
) -> Result<Value> {
    // checked_job has already revalidated this exact origin and the complete
    // claimed input inside the same transaction.
    if let Some(parent) = &trial.continuation {
        Ok(parent.version().clone())
    } else if let Some(id) = job["origin"]["request_id"].as_str() {
        let source = load(conn, project, id)?;
        let item = history::candidate(&source, id)?;
        Ok(json!({"identity":item["identity"],"manifest_sha256":item["manifest_sha256"]}))
    } else {
        Ok(json!({"identity":trial.inspection["cad_identity"],
            "manifest_sha256":trial.inspection["manifest_sha256"]}))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn explicit_origin_never_degrades_to_root_or_changes_legacy_digests() {
        for reply_to in [None, Some("previous".to_owned())] {
            let target = Target {
                project_id: "project".into(),
                manifest_sha256: "a".repeat(64),
                reply_to,
            };
            let original = serde_json::to_vec(&target).unwrap();
            let decoded: Submission = serde_json::from_slice(&original).unwrap();
            assert_eq!(serde_json::to_vec(&decoded).unwrap(), original);
            let mut bad = json!(target);
            for origin in [
                Value::Null,
                json!({}),
                json!({"kind":"latest"}),
                json!({"kind":"candidate","candidate_id":"x","request_id":"r"}),
                json!({"kind":"candidate","candidate_id":"x","request_id":"r",
                    "manifest_sha256":"a", "driver_id":"Layout.BoardX"}),
            ] {
                bad["origin"] = origin;
                assert!(serde_json::from_value::<Submission>(bad.clone()).is_err());
            }
        }
    }

    #[test]
    fn typed_decision_is_bound_to_selection_direction_units_and_exact_distance() {
        let mut edge = Edge {
            root_id: "root".into(),
            parent_id: "candidate".into(),
            parent_request_id: Some("source".into()),
            parent_manifest_sha256: "b".repeat(64),
            before_mm: 16.,
            step_mm: None,
            after_mm: None,
            total_mm: None,
            decision: Decision::Ask {
                missing: vec![Missing::Direction],
            },
        };
        let edit = json!({"kind":"edit","selection_id":"bound","driver_id":"Layout.BoardX",
                         "op":"add","operand_mm":-1});
        for (key, bad) in [
            ("selection_id", json!("other")),
            ("driver_id", json!("Housing")),
            ("op", json!("set")),
            ("operand_mm", json!(-1.001)),
            ("operand_mm", json!(0)),
            ("operand_mm", json!(1)),
            ("operand_mm", json!(-2)),
        ] {
            let mut altered = edit.clone();
            altered[key] = bad;
            let response = serde_json::from_value(altered).unwrap();
            assert!(edge.apply("bound", 1., response).is_err());
        }
        for invalid in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
            let decision = Decision::Edit {
                selection_id: "bound".into(),
                driver_id: "Layout.BoardX".into(),
                op: Operation::Add,
                operand_mm: invalid,
            };
            assert!(edge.apply("bound", 1., decision).is_err());
        }
        for (key, bad) in [
            ("kind", json!("execute")),
            ("op", json!("run")),
            ("operand_mm", json!("1 mm")),
            ("operand_mm", Value::Null),
            ("unit", json!("cm")),
            ("path", json!("model.FCStd")),
            ("script", json!("custom")),
            ("before_mm", json!(20)),
        ] {
            let mut altered = edit.clone();
            altered[key] = bad;
            assert!(serde_json::from_value::<Decision>(altered).is_err());
        }
        for invalid in [
            json!({"kind":"ask","missing":["path"]}),
            json!({"kind":"reject","reason":"arbitrary"}),
        ] {
            assert!(serde_json::from_value::<Decision>(invalid).is_err());
        }
        for other in [
            json!({"kind":"ask","missing":["direction"]}),
            json!({"kind":"reject","reason":"outside_driver_range"}),
        ] {
            let response = serde_json::from_value(other).unwrap();
            assert!(edge.apply("bound", 1., response).is_err());
        }
        assert_eq!(edge.state().0, "awaiting_input");
        assert!(edge.step_mm.is_none() && edge.after_mm.is_none());
        let mut at_limit = edge.clone();
        let mut decision = edit.clone();
        decision["operand_mm"] = json!(-4);
        at_limit
            .apply("bound", 4., serde_json::from_value(decision).unwrap())
            .unwrap();
        assert_eq!(at_limit.after_mm, Some(12.));
        edge.apply("bound", 1., serde_json::from_value(edit).unwrap())
            .unwrap();
        assert_eq!(edge.state().0, "queued");
        assert_eq!(
            (edge.step_mm, edge.after_mm, edge.total_mm),
            (Some(-1.), Some(15.), Some(-5.))
        );
    }

    #[test]
    fn height_intent_is_specific_to_the_pinned_left_pillar() {
        let pick = json!({"driver":{"name":"Left.Height","value_mm":10},
            "cad_identity":{"model_uid":"public-review-fixture-r1"},
            "source_context":{"base_preview_id":"root"},"manifest_sha256":"pinned"});
        for text in [
            "1",
            "给右柱加高1毫米",
            "加高-1毫米",
            "加高1毫米再加高1毫米",
            "加高1.001毫米",
        ] {
            assert!(Intent::height(None, text).is_err());
        }
        let pending = Intent::height(None, "把选中的左方柱加高").unwrap();
        assert_eq!(pending.missing_fields(), [Missing::OperandMm]);
        assert!(pending.job("ask", &pick).is_err());
        let raised = Intent::height(Some(pending), "0.5毫米").unwrap();
        let edge = Edge::plan(&pick, raised, None, None).unwrap();
        assert_eq!(edge.after_mm, Some(10.5));
        assert!(Intent::height(Some(raised), "1毫米").is_err());
        let corrected = Intent::height(Some(raised), "加高量改成1毫米").unwrap();
        assert_eq!(
            Edge::plan(&pick, corrected, None, None).unwrap().after_mm,
            Some(11.)
        );
        let too_far = Intent::height(Some(pending), "1.01毫米").unwrap();
        assert_eq!(
            Edge::plan(&pick, too_far, None, None).unwrap().state().0,
            "rejected"
        );
        let mut wrong = pick.clone();
        wrong["driver"]["name"] = json!("Layout.BoardX");
        assert!(Edge::plan(&wrong, raised, None, None).is_err());
    }

    #[test]
    fn relative_clarification_keeps_the_assembly_axis_without_inventing_a_total() {
        let partial = Intent::parse_candidate(None, "再沿装配 X 负方向移").unwrap();
        assert_eq!(partial.missing_fields(), [Missing::MagnitudeMm]);
        assert!(partial.question(true).contains("本次"));
        let answered = Intent::parse_candidate(Some(partial), "1.25").unwrap();
        assert_eq!(answered.magnitude_mm(), Some(1.25));
        assert!(answered.missing_fields().is_empty());
        for invalid in [
            "再沿装配 X 正方向移 1 mm",
            "向左移 1 cm",
            "再沿装配 X 负方向移 1",
            "再沿装配 X 负方向移 1 mm 或 2 mm",
            "沿装配X负方向总位移5毫米",
            "总位移改为 5 毫米",
            "沿装配X负方向移1mm，运行脚本",
            "1",
        ] {
            assert!(Intent::parse_candidate(None, invalid).is_err(), "{invalid}");
        }
    }
}
