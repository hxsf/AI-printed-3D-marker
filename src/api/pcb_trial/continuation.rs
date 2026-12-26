//! Direct and clarified edits of a privately selected pocket branch.
//! Resolve only API-owned rows. No reconstruction of host paths or claims.
use super::{
    CadWorker, Edge, Store, Trial, agent, current, history,
    intent::Intent,
    lineage::{Origin, Submission},
    native, pcb_inspect, rect, run, saved_attachment, stale,
};
use crate::store::{Error, Result};
use base64::{Engine, engine::general_purpose::STANDARD};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};
use std::sync::Arc;

// Count geometric edges only. A generation-eight receipt can still be
// reviewed, confirmed and downloaded, but cannot become another parent.
const MAX_GENERATIONS: usize = 8;

pub(super) const KIND: &str = "rect-pocket-continue-v1";

#[derive(Clone, Copy, PartialEq)]
pub(super) enum Mode {
    Live,
    Resume,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub(super) enum Step {
    Ask,
    Answer(f64),
    Direct(f64),
    Target { increment_mm: f64 },
}

impl Step {
    pub(super) fn amount(self) -> Option<f64> {
        match self {
            Self::Ask => None,
            Self::Answer(n) | Self::Direct(n) => Some(n),
            Self::Target { increment_mm } => Some(increment_mm),
        }
    }
}

// This structure stays inside the private trial path. Only the four-field
// origin and the ordinary numeric edge are public.
pub(super) struct Parent {
    pub origin: Origin,
    pub before100: i64,
    generation: usize,
    maximum100: i64,
    pub archive: Value,
}

impl Parent {
    pub fn version(&self) -> &Value {
        &self.archive["version"]
    }

    pub fn depth(&self) -> f64 {
        self.before100 as f64 / 100.
    }

    // Parse only after resolving the explicit origin and any question. No
    // free-standing quantity or new instruction can stand in for an answer.
    pub fn step(&self, text: &str, replying: bool) -> Result<Step> {
        if text.len() > 512 {
            return Err(agent::unsupported());
        }
        let text = text.trim();
        let command = text.strip_suffix('。').unwrap_or(text).trim_end();
        let command = command.strip_prefix('请').unwrap_or(command);
        let subject = command.strip_prefix('把').unwrap_or(command);
        if let Some(quantity) = subject.strip_prefix("槽深").and_then(|s| {
            s.strip_prefix("改到")
                .or_else(|| s.strip_prefix("改为"))
                .or_else(|| s.strip_prefix("改成"))
        }) {
            if replying {
                return Err(stale());
            }
            // The target is absolute. Derive the only permitted add from
            // the verified direct parent, including when rereading the turn.
            let target100 = explicit_mm100(quantity)?;
            if target100 <= self.before100 {
                return Err(agent::unsupported());
            }
            if target100 > self.maximum100 {
                return Err(outside());
            }
            return Ok(Step::Target {
                increment_mm: (target100 - self.before100) as f64 / 100.,
            });
        }
        // Match the whole missing-amount command in pocketCommand order.
        let action = subject
            .strip_prefix("这个槽")
            .or_else(|| subject.strip_prefix("该槽"))
            .unwrap_or(subject);
        let question = action
            .strip_prefix("再加深")
            .or_else(|| action.strip_prefix("再深"))
            .is_some_and(|tail| matches!(tail.trim_start(), "一点" | "一些"));
        if replying {
            if question || increment(text, self.before100, self.maximum100).is_ok() {
                return Err(stale());
            }
            let n = agent::evidence(text, true)
                .map_err(|_| agent::unsupported())?
                .filter(|v| *v > 0.)
                .ok_or_else(agent::unsupported)?;
            if (n * 100.).round() as i64 > self.maximum100 - self.before100 {
                return Err(outside());
            }
            return Ok(Step::Answer(n));
        }
        if question {
            return if self.before100 < self.maximum100 {
                Ok(Step::Ask)
            } else {
                Err(outside())
            };
        }
        increment(text, self.before100, self.maximum100).map(Step::Direct)
    }

    pub fn check_intent(
        &self,
        scope: agent::Scope,
        intent: Intent,
        text: &str,
        replying: bool,
    ) -> Result<()> {
        let step = self.step(text, replying).map_err(|_| stale())?;
        if intent != Intent::increment(scope, step.amount()) {
            return Err(stale());
        }
        Ok(())
    }

    // Called in root-to-leaf order. source.continuation, if present, was
    // independently verified in this same transaction before reading source.
    pub fn verify(
        conn: &Connection,
        project: &str,
        origin: &Origin,
        source: &Trial,
    ) -> Result<Self> {
        let Origin::Candidate {
            request_id,
            candidate_id,
            manifest_sha256,
        } = origin;
        let generation = source.continuation.as_ref().map_or(1, |p| p.generation + 1);
        if generation >= MAX_GENERATIONS {
            return Err(stale());
        }
        let item = history::candidate(source, request_id)?;
        if item["candidate_id"] != *candidate_id
            || item["manifest_sha256"] != *manifest_sha256
            || item.get("native_file").is_none()
        {
            return Err(stale());
        }
        if source.continuation.is_none() {
            verify_turn(conn, project, request_id, source, None)?;
        }
        let receipt = history::receipt(conn, &source.sid, request_id)?.ok_or_else(stale)?;
        native::check_receipt(&receipt, project, &source.sid, item)?;
        let (raw, root) = native::review(conn, project, source, request_id, item)?;
        let version = json!({"identity":item["identity"], "manifest_sha256":item["manifest_sha256"],
                           "fcstd_sha256":item["native_file"]["sha256"]});
        let artifact = |name: &str| -> Result<Vec<u8>> {
            // review has rehashed all four assets in this same transaction.
            conn.query_row(
                "SELECT content FROM pcb_trial_artifacts
                      WHERE request_id=?1 AND candidate_id=?2 AND name=?3
                      AND typeof(content)='blob' AND length(content) BETWEEN 1 AND 65536",
                params![request_id, item["candidate_id"].as_str(), name],
                |r| r.get(0),
            )
            .optional()?
            .ok_or_else(stale)
        };
        let brep = artifact("model.brep")?;
        let index = artifact("geometry-index.json")?;
        let geometry = super::bridge::evidence(&index).map_err(|_| stale())?;
        let binding = rect::Binding::read(&source.inspection["binding"])?;
        let depth = item["after_mm"].as_f64().ok_or_else(stale)?;
        // Binding::floor proves uniqueness by geometric bounds and area.
        // The same face ordinal on R or a sibling does not identify this face.
        let floor = geometry["faces"]
            .as_array()
            .filter(|rows| rows.len() == 11)
            .and_then(|rows| {
                rows.iter().map(|r| &r["reference"]).find(|r| {
                    binding
                        .floor(&geometry, &version["identity"], r, depth)
                        .is_ok()
                })
            })
            .ok_or_else(stale)?;
        let mut archive = json!({
            "root_version":root, "version":version, "confirmation_id":receipt["confirmation_id"],
            "floor_reference":floor,
            "manifest_base64":STANDARD.encode(&raw.manifest), "fcstd_base64":STANDARD.encode(&raw.content),
            "brep_base64":STANDARD.encode(brep), "index_base64":STANDARD.encode(index)
        });
        if let Some(upstream) = &source.continuation {
            // Derive the expected manifest base from the verified preceding
            // edge, never from the manifest being transported.
            archive["source_base_preview_id"] =
                upstream.version()["identity"]["preview_id"].clone();
        }
        Ok(Self {
            origin: origin.clone(),
            before100: rect::units(depth)?,
            maximum100: binding.dims100[2] - 100,
            generation,
            archive,
        })
    }

    pub fn save(&self, conn: &Connection, request: &str) -> Result<()> {
        let Origin::Candidate {
            request_id,
            candidate_id,
            manifest_sha256,
        } = &self.origin;
        conn.execute(
            "INSERT INTO rect_pocket_parents(request_id,parent_request_id,parent_id,
                     parent_manifest_sha256,parent_native_sha256,confirmation_id)
                     VALUES (?1,?2,?3,?4,?5,?6)",
            params![
                request,
                request_id,
                candidate_id,
                manifest_sha256,
                self.version()["fcstd_sha256"].as_str(),
                self.archive["confirmation_id"].as_str()
            ],
        )?;
        Ok(())
    }
}

struct Pin {
    origin: Origin,
    native_sha256: String,
    confirmation_id: String,
}

impl Pin {
    fn request_id(&self) -> &str {
        let Origin::Candidate { request_id, .. } = &self.origin;
        request_id
    }

    fn matches(&self, parent: &Parent) -> bool {
        self.origin == parent.origin
            && parent.version()["fcstd_sha256"] == self.native_sha256
            && parent.archive["confirmation_id"] == self.confirmation_id
    }
}

fn pin(conn: &Connection, request: &str) -> Result<Option<Pin>> {
    Ok(conn
        .query_row(
            "SELECT parent_request_id,parent_id,parent_manifest_sha256,
                 parent_native_sha256,confirmation_id FROM rect_pocket_parents WHERE request_id=?1",
            [request],
            |r| {
                let origin = Origin::Candidate {
                    request_id: r.get(0)?,
                    candidate_id: r.get(1)?,
                    manifest_sha256: r.get(2)?,
                };
                Ok(Pin {
                    origin,
                    native_sha256: r.get(3)?,
                    confirmation_id: r.get(4)?,
                })
            },
        )
        .optional()?)
}

struct SavedTurn {
    submission: String,
    text: String,
    generation: String,
}

fn saved_turn(
    conn: &Connection,
    project: &str,
    request: &str,
    trial: &Trial,
    origin: Option<&Origin>,
) -> Result<SavedTurn> {
    let (turn, digest, raw): (SavedTurn, String, String) = conn.query_row(
        "SELECT m.submission_id,m.text,c.generation_sha256,m.request_sha256,m.attachments
         FROM conversation_messages m JOIN conversation_source_inputs i ON i.message_id=m.id
         JOIN selected_provider_calls c ON c.session_id=m.session_id AND c.submission_id=m.submission_id
         WHERE m.id=?1 AND m.session_id=?2 AND i.context=?3
           AND c.request_id=?4 AND c.outcome='committed' AND c.request_sha256=m.request_sha256
           AND c.preceding_message_id=coalesce((SELECT max(id) FROM conversation_messages
                                  WHERE session_id=m.session_id AND id<m.id),0)",
        params![trial.id, trial.sid, trial.inspection["source_context"].to_string(), request],
        |r| {
            let turn = SavedTurn {
                submission: r.get(0)?,
                text: r.get(1)?,
                generation: r.get(2)?,
            };
            Ok((turn, r.get(3)?, r.get(4)?))
        },
    ).optional()?.ok_or_else(stale)?;
    let mut attachments: Value = serde_json::from_str(&raw).map_err(|_| stale())?;
    if origin.is_none() && trial.reply_to.is_none() {
        // freeze() embeds the annotation. Recover only the original input
        // fields, including its capture view, for the typed request digest.
        let [pick] = attachments.as_array_mut().ok_or_else(stale)?.as_mut_slice() else {
            return Err(stale());
        };
        let src = &pick["source"];
        if src["kind"] != "annotation"
            || pick["id"] != trial.inspection["attachment_id"]
            || pick["preview_id"] != trial.inspection["source_context"]["base_preview_id"]
            || src["annotation"]["reference"] != trial.inspection["reference"]
        {
            return Err(stale());
        }
        pick["source"] = json!({"kind":"annotation", "annotation_id":src["annotation"]["id"], "view":src["view"]});
    } else if attachments.as_array().is_none_or(|a| !a.is_empty()) {
        return Err(stale());
    }
    // Recreate the same typed input as send_trial, including the distinction
    // between a standalone command and an answer with an explicit origin.
    let target = Submission {
        target: super::Target {
            project_id: project.into(),
            manifest_sha256: trial.inspection["manifest_sha256"]
                .as_str()
                .ok_or_else(stale)?
                .into(),
            reply_to: trial.reply_to.clone(),
        },
        origin: origin.cloned(),
    };
    let input: crate::conversation::MessageInput = serde_json::from_value(json!({
        "submission_id":turn.submission, "text":turn.text, "attachments":attachments,
        "source_context":trial.inspection["source_context"], "pcb_trial":target
    }))
    .map_err(|_| stale())?;
    if crate::snapshot::hash(&serde_json::to_vec(&input)?) != digest {
        return Err(stale());
    }
    Ok(turn)
}

fn read_trial(conn: &Connection, project: &str, id: &str) -> Result<Trial> {
    super::load_base(conn, project, id).map_err(|e| if e.status == 404 { stale() } else { e })
}

// Follow only geometric parent pins. H is a conversation predecessor, not
// another geometric generation. Bound the walk before any archive reads.
pub(super) fn retained(
    conn: &Connection,
    project: &str,
    request: &str,
    t: &Trial,
) -> Result<Option<Parent>> {
    let mut chain = Vec::new();
    let mut seen = std::collections::HashSet::from([request.to_owned()]);
    let mut next = pin(conn, request)?;
    let mut before = t.root;
    while let Some(edge) = next {
        let request_id = edge.request_id();
        if chain.len() + 1 >= MAX_GENERATIONS || !seen.insert(request_id.to_owned()) {
            return Err(stale());
        }
        let source = read_trial(conn, project, request_id)?;
        if source.id >= before || source.sid != t.sid || source.inspection != t.inspection {
            return Err(stale());
        }
        before = source.root;
        next = pin(conn, request_id)?;
        chain.push((edge, source));
    }
    if t.inspection["message_id"] != before {
        return Err(stale());
    }

    // Never carry ancestor files into the next parent_archive. The previous
    // hop lives only long enough to check the child against it.
    let mut parent = None;
    for (edge, mut source) in chain.into_iter().rev() {
        if parent.is_some() {
            verify_turn(conn, project, edge.request_id(), &source, parent.as_ref())?;
        }
        source.continuation = parent;
        let checked = Parent::verify(conn, project, &edge.origin, &source)?;
        if !edge.matches(&checked) {
            return Err(stale());
        }
        parent = Some(checked);
    }
    if parent.is_some() {
        verify_turn(conn, project, request, t, parent.as_ref())?;
    }
    Ok(parent)
}

// Reconstruct the scope from the original submission. A consumed H remains
// evidence, even though it is no longer an available question.
fn verify_turn(
    conn: &Connection,
    project: &str,
    request: &str,
    t: &Trial,
    parent: Option<&Parent>,
) -> Result<()> {
    let origin = parent.map(|p| &p.origin);
    let turn = saved_turn(conn, project, request, t, origin)?;
    let scope = if let Some(question) = &t.reply_to {
        let h = read_trial(conn, project, question)?;
        let same_origin = match (parent, pin(conn, question)?) {
            (None, None) => h.inspection["message_id"] == h.id,
            (Some(p), Some(edge)) => edge.matches(p),
            _ => false,
        };
        if !same_origin
            || h.id != t.root
            || h.id >= t.id
            || h.root != h.id
            || h.status != "rejected"
            || h.result.as_ref() != Some(&json!({"reason":"stale_selection"}))
            || h.reply_to.is_some()
            || h.sid != t.sid
            || h.inspection != t.inspection
            || !super::adjacent(conn, &t.sid, h.id, Some(t.id))?
        {
            return Err(stale());
        }
        let original = saved_turn(conn, project, question, &h, origin)?;
        let scope = agent::Scope::new(project, &original.submission)?;
        if turn.generation != original.generation || h.intent != Intent::increment(scope, None) {
            return Err(stale());
        }
        match parent {
            Some(p) => p.check_intent(scope, h.intent, &original.text, false)?,
            None => scope.check(h.intent, &original.text, false)?,
        }
        Edge::verify_question(conn, question, &h, parent)?;
        scope
    } else {
        if parent.is_none() || t.root != t.id {
            return Err(stale());
        }
        agent::Scope::new(project, &turn.submission)?
    };
    match parent {
        Some(p) => p.check_intent(scope, t.intent, &turn.text, t.reply_to.is_some()),
        None => scope.check(t.intent, &turn.text, true),
    }
}

// Only an exact proposal can spend a BREP query. Rebind after the await,
// including the parent's confirmation and native identity, before projection.
// Prepared::accept repeats these checks under the eventual writer lock.
pub(super) async fn reproject(
    store: Arc<Store>,
    worker: &CadWorker,
    target: &Submission,
    inspection: &Value,
    proposal: &agent::Proposal,
) -> Result<()> {
    let sid = inspection["session_id"].as_str().ok_or_else(stale)?;
    let attachment = {
        let (sid, pick, target) = (sid.to_owned(), inspection.clone(), target.clone());
        let (intent, decision) = (proposal.intent, proposal.decision.clone());
        run(store.clone(), move |s| {
            let mut db = s.connection()?;
            let tx = db.transaction()?;
            let context = &pick["source_context"];
            current(
                s,
                &tx,
                &target.target.project_id,
                &sid,
                context,
                &target.target.manifest_sha256,
            )?;
            let binding = target.resolve(&tx, &sid, context, None)?;
            if binding.continuation.is_none()
                || binding.inspection() != Some(&pick)
                || binding.freeze(&pick, intent)?.decision != decision
            {
                return Err(stale());
            }
            saved_attachment(
                &tx,
                &sid,
                pick["message_id"].as_i64().ok_or_else(stale)?,
                pick["attachment_id"].as_str().ok_or_else(stale)?,
            )
        })
        .await?
    };
    let mut projected = pcb_inspect::project_message(
        store,
        worker,
        sid.to_owned(),
        attachment,
        inspection["source_context"].clone(),
        target.target.manifest_sha256.clone(),
    )
    .await?;
    projected["message_id"] = inspection["message_id"].clone();
    if projected != *inspection {
        return Err(stale());
    }
    Ok(())
}

fn outside() -> Error {
    Error::new(
        422,
        "outside_driver_range",
        "加深后必须至少保留 1 毫米底厚。",
    )
}

// Standalone explicit commands require a unit. Only a bound answer can
// rely on the question's millimetres.
fn increment(text: &str, before: i64, limit: i64) -> Result<f64> {
    let unsupported = agent::unsupported;
    if text.len() > 512 {
        return Err(unsupported());
    }
    let text = text.trim();
    let text = text.strip_suffix('。').unwrap_or(text).trim_end();
    let quantity = text
        .strip_prefix("再深")
        .or_else(|| text.strip_prefix("再加深"))
        .ok_or_else(unsupported)?;
    let step = explicit_mm100(quantity)?;
    if step == 0 {
        return Err(unsupported());
    }
    if step > limit - before {
        return Err(outside());
    }
    Ok(step as f64 / 100.)
}

fn explicit_mm100(quantity: &str) -> Result<i64> {
    let unsupported = agent::unsupported;
    let quantity = quantity
        .strip_suffix("毫米")
        .or_else(|| quantity.strip_suffix("mm"))
        .ok_or_else(unsupported)?
        .trim();
    let (whole, frac) = quantity.split_once('.').unwrap_or((quantity, "0"));
    if whole.is_empty()
        || !(1..=2).contains(&frac.len())
        || !whole
            .bytes()
            .chain(frac.bytes())
            .all(|n| n.is_ascii_digit())
    {
        return Err(unsupported());
    }
    let units = whole
        .parse::<i64>()
        .ok()
        .and_then(|i| i.checked_mul(100))
        .ok_or_else(outside)?;
    let cents =
        frac.parse::<i64>().map_err(|_| unsupported())? * if frac.len() == 1 { 10 } else { 1 };
    units.checked_add(cents).ok_or_else(outside)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn pocket(before100: i64) -> Parent {
        Parent {
            origin: Origin::Candidate {
                request_id: "parent".into(),
                candidate_id: "candidate".into(),
                manifest_sha256: "a".repeat(64),
            },
            before100,
            maximum100: 1100,
            generation: 1,
            archive: Value::Null,
        }
    }

    #[test]
    fn a_question_and_an_answer_cannot_become_standalone_edits() {
        let p = pocket(600);
        for text in [
            "再深一些",
            "再深一点",
            "请把这个槽再加深一些。",
            "该槽再深 一些",
            "请再加深一点。",
            "这个槽再深一点",
            "  请把该槽再深一些。  ",
        ] {
            assert_eq!(p.step(text, false).unwrap(), Step::Ask);
            assert_eq!(p.step(text, true).unwrap_err().code, "stale_selection");
        }
        let long = format!("再深{}一些", " ".repeat(501));
        assert_eq!(long.len(), 513);
        assert!(p.step(&long, false).is_err());
        assert_eq!(p.step("再加深 0.5 毫米", false).unwrap(), Step::Direct(0.5));
        assert_eq!(p.step("再深1mm", false).unwrap(), Step::Direct(1.));
        assert_eq!(p.step("再深1mm", true).unwrap_err().code, "stale_selection");
        for (text, amount) in [
            ("1 mm", 1.),
            ("0.5 mm", 0.5),
            ("0.01 毫米。", 0.01),
            ("5", 5.),
        ] {
            assert!(p.step(text, false).is_err());
            assert_eq!(p.step(text, true).unwrap(), Step::Answer(amount));
        }
        for text in [
            "取消",
            "再深一些，改为减浅",
            "不要再深一点",
            "请再深一些。取消",
            "再深1mm或2mm",
            "再深0.5",
            "再深一点。。",
            "再深",
            "改成7mm",
            "1或2",
            "0",
            "-1mm",
            "+1mm",
            "1e0",
            "0.001mm",
        ] {
            assert!(p.step(text, true).is_err(), "{text}");
            assert!(p.step(text, false).is_err(), "{text}");
        }
        for text in ["5.01", "6 毫米"] {
            assert_eq!(p.step(text, true).unwrap_err().code, "outside_driver_range");
        }
        let last = pocket(1099);
        assert_eq!(last.step("0.01", true).unwrap(), Step::Answer(0.01));
        assert_eq!(
            last.step("0.02", true).unwrap_err().code,
            "outside_driver_range"
        );
        assert_eq!(
            pocket(1100).step("再深一点", false).unwrap_err().code,
            "outside_driver_range"
        );
    }

    #[test]
    fn target_depth_uses_the_selected_parent_and_is_never_an_answer() {
        let p = pocket(550);
        let (scope, _) = agent::tests::fixture(true);
        let half = Intent::increment(scope, Some(0.5));
        for text in [
            "把槽深改到6毫米",
            "槽深改为 6 mm",
            "槽深改成6.0mm",
            " 请把槽深改为 6.00 毫米。 ",
        ] {
            assert_eq!(
                p.step(text, false).unwrap(),
                Step::Target { increment_mm: 0.5 }
            );
            assert_eq!(p.step(text, true).unwrap_err().code, "stale_selection");
            p.check_intent(scope, half, text, false).unwrap();
            assert!(p.check_intent(scope, half, text, true).is_err());
            assert!(pocket(551).check_intent(scope, half, text, false).is_err());
            assert!(
                p.check_intent(scope, Intent::increment(scope, Some(6.)), text, false)
                    .is_err()
            );
        }
        assert_eq!(
            pocket(551).step("把槽深改到6毫米", false).unwrap().amount(),
            Some(0.49)
        );
        assert_eq!(
            pocket(1099).step("槽深改为11mm", false).unwrap().amount(),
            Some(0.01)
        );
        assert_eq!(
            p.step("槽深改为11.01mm", false).unwrap_err().code,
            "outside_driver_range"
        );
        for text in [
            "槽深改到5.50mm",
            "槽深改到5.49mm",
            "槽深改到0mm",
            "槽深改为6",
            "槽深改为6厘米",
            "改到6mm",
            "把槽宽改到6mm",
            "把槽偏移到6mm",
            "不要把槽深改到6毫米",
            "槽深改为约6mm",
            "槽深改为6或7mm",
            "槽深改为6mm，槽宽7mm",
            "槽深改为6mm。取消",
            "槽深改到6mm。。",
            "槽深改为+6mm",
            "槽深改为-6mm",
            "槽深改为6e0mm",
            "槽深改为6.001mm",
            "槽深改到6. 0mm",
            "槽深改到92233720368547758.08mm",
            "槽深改为999999999999999999999mm",
        ] {
            assert!(p.step(text, false).is_err(), "{text}");
            assert!(p.step(text, true).is_err(), "{text}");
        }
    }

    #[test]
    fn only_explicit_positive_relative_pocket_steps_fit() {
        for (text, n) in [
            ("再深1mm", 1.),
            ("再加深 0.5 毫米", 0.5),
            ("再深0.01mm。", 0.01),
            ("再深5毫米", 5.),
        ] {
            assert_eq!(increment(text, 600, 1100).unwrap(), n);
        }
        for text in [
            "再深",
            "深1mm",
            "1mm",
            "再加深0mm",
            "再深1",
            "改成7mm",
            "再深-1mm",
            "再深+1mm",
            "再深0.001mm",
            "再深1或2mm",
            "再深1mm，取消",
            "再深 1 0 mm",
            "再深1e1mm",
        ] {
            assert!(increment(text, 600, 1100).is_err(), "{text}");
        }
        for text in ["再深5.01mm", "再深6mm", "再加深100毫米"] {
            assert_eq!(
                increment(text, 600, 1100).unwrap_err().code,
                "outside_driver_range"
            );
        }
    }
}
