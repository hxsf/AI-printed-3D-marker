//! Follow-ups keep the preceding exchange and a bounded run of short requests.
//! This context never chooses an edit target, grants permission or restores picks.
use super::Selection;
use crate::{
    message_source::SourceContext,
    snapshot::{hash, indexed_parts},
    source_edit::{Picks, verified_geometry},
    store::{Error, Result},
};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};

pub(super) const REPLY_PREFIX: &str = "模型回复（未建模） · ";

impl Selection {
    pub(super) fn generation(&self) -> String {
        hash(self.version.as_bytes())
    }

    /// Resolve the reference while the accepted input and attempt are still
    /// inside the same write transaction. Never skip over an intervening input.
    pub(crate) fn bind_turn(
        &self,
        db: &Connection,
        id: &str,
        message: &Value,
        context: &SourceContext,
        outcome: &mut Value,
    ) -> Result<()> {
        let generation = self.generation();
        let previous: Option<String> = if let Some(candidate) = &context.correction_of {
            // An explicit redo already permits the selected edit. Never add
            // older dialogue to it across an unrelated configuration change.
            let can_recall: bool = db.query_row(
                "SELECT json_extract(i.context,'$.clarification_of') IS NULL OR t.generation IS ?2
                   FROM previews p JOIN conversation_source_inputs i ON i.attempt_id=p.attempt_id
                   LEFT JOIN model_turns t ON t.attempt_id=p.attempt_id WHERE p.id=?1",
                params![candidate, generation],
                |r| r.get(0),
            )?;
            if !can_recall {
                return Err(Error::new(
                    409,
                    "source_correction_stale",
                    "模型设置已更改，无法引用原追问。请在原版重新说明完整要求。",
                ));
            }
            None
        } else if let Some(question) = &context.clarification_of {
            // A failed answer advances the session, not the original ask.
            // A future redo follows only the accepted, explicitly restored link.
            let (previous, restored, revision): (Option<String>, bool, i64) = db.query_row(
                "SELECT CASE WHEN json_type(a.checkpoint,'$.after_build_preview_id') IS NULL
                             THEN t.previous END, t.generation<>q.generation, a.input_revision
                   FROM model_turns t JOIN attempts a ON a.id=t.attempt_id
                   JOIN model_questions q ON q.attempt_id=t.attempt_id
                  WHERE t.attempt_id=?1 AND q.generation=?2 AND q.session_id=?3",
                params![question, generation, message["session_id"].as_str()],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )?;
            if revision < context.expected_input_revision {
                outcome["recovered_question_revision"] = json!(revision);
            }
            if restored {
                outcome["question_reauthorized"] = json!(true);
                None
            } else {
                previous
            }
        } else {
            db.query_row(
                "SELECT t.attempt_id
                   FROM attempts a JOIN model_turns t ON t.attempt_id=a.id
                   JOIN conversation_source_inputs i ON i.attempt_id=a.id
                  WHERE a.session_id=(SELECT session_id FROM attempts WHERE id=?1)
                    AND a.input_revision=?2 AND a.state='completed' AND t.generation=?3
                    AND i.message_id=(SELECT id FROM conversation_messages
                        WHERE session_id=a.session_id AND id<?4 ORDER BY id DESC LIMIT 1)
                    AND ((a.base_preview_id IS ?5
                          AND json_extract(i.context,'$.source_commit_id') IS ?6
                          AND NOT EXISTS (SELECT 1 FROM previews p WHERE p.session_id=a.session_id AND p.attempt_id=a.id)
                          AND (t.reply_event_id IS NOT NULL
                            OR (a.checkpoint IS NULL AND a.base_preview_id IS NOT NULL
                                AND EXISTS (SELECT 1 FROM events e WHERE e.session_id=a.session_id
                                    AND e.attempt_id=a.id AND e.kind='progress'
                                    AND json_extract(e.payload,'$.measured_preview_id')=?5))))
                      OR EXISTS (SELECT 1 FROM previews p LEFT JOIN preview_source_commits c ON c.preview_id=p.id
                          WHERE p.id=?5 AND p.attempt_id=a.id AND p.session_id=a.session_id
                            AND p.input_revision=a.input_revision AND c.commit_id IS ?6))",
                params![
                    id,
                    context.expected_input_revision,
                    generation,
                    message["id"].as_i64().ok_or_else(Error::missing)?,
                    context.base_preview_id,
                    context.source_commit_id
                ],
                |r| r.get(0),
            )
            .optional()?
        };
        db.execute(
            "INSERT INTO model_turns(attempt_id,generation,previous) VALUES (?1,?2,?3)",
            params![id, generation, previous],
        )?;
        Ok(())
    }

    pub(super) fn previous_turn(&self, db: &Connection, id: &str) -> Result<Option<Value>> {
        let generation = self.generation();
        let prior = db.query_row(
            "SELECT a.input_revision, m.text, json_extract(e.payload,'$.message'),
                    p.input_revision, result.input_revision, a.id, current.base_preview_id,
                    CASE WHEN result.id IS NULL AND json_array_length(m.attachments)>0
                         THEN m.attachments END, s.cad_identity
               FROM model_turns t JOIN attempts current ON current.id=t.attempt_id
               JOIN model_turns prior ON prior.attempt_id=t.previous AND prior.generation=t.generation
               JOIN attempts a ON a.id=prior.attempt_id AND a.session_id=current.session_id
               JOIN conversation_source_inputs i ON i.attempt_id=a.id
               JOIN conversation_messages m ON m.id=i.message_id AND m.session_id=a.session_id
               LEFT JOIN previews p ON p.id=a.base_preview_id AND p.session_id=a.session_id
               LEFT JOIN preview_snapshots s ON s.preview_id=current.base_preview_id
               LEFT JOIN previews result ON result.id=current.base_preview_id AND result.attempt_id=a.id
                    AND result.session_id=a.session_id AND result.input_revision=a.input_revision
               LEFT JOIN events e ON e.id=prior.reply_event_id AND e.attempt_id=a.id AND e.session_id=a.session_id
                    AND e.preview_id IS result.id AND e.kind='progress'
                    AND json_extract(e.payload,'$.stage')='model_reply'
                    AND json_extract(e.payload,'$.input_revision')=a.input_revision
              WHERE t.attempt_id=?1 AND t.generation=?2 AND a.state='completed'
                AND ((a.base_preview_id IS current.base_preview_id AND (e.id IS NOT NULL OR a.checkpoint IS NULL)
                      AND NOT EXISTS (SELECT 1 FROM previews b WHERE b.session_id=a.session_id AND b.attempt_id=a.id))
                  OR result.id IS NOT NULL)",
            params![id, generation],
            |r| {
                let mut v = json!({"turn":r.get::<_,i64>(0)?,
                    "base_revision":r.get::<_,Option<i64>>(3)?});
                let mut clipped = false;
                let mut excerpt = |s: &str| {
                    let n = s.floor_char_boundary(2048);
                    clipped |= n < s.len();
                    json!(&s[..n])
                };
                v["user"] = excerpt(&r.get::<_,String>(1)?);
                if let Some(reply) = r.get::<_,Option<String>>(2)? {
                    v["reply"] = excerpt(reply.strip_prefix(REPLY_PREFIX).unwrap_or(&reply));
                }
                if let Some(rev) = r.get::<_,Option<i64>>(4)? {
                    v["result_revision"] = json!(rev);
                }
                if clipped {
                    v["truncated"] = json!(true);
                }
                Ok((v, r.get::<_,String>(5)?, r.get::<_,Option<String>>(6)?,
                    r.get::<_,Option<String>>(7)?, r.get::<_,Option<String>>(8)?))
            },
        ).optional()?;
        let Some((mut turn, attempt, base, tags, identity)) = prior else {
            return Ok(None);
        };
        // On a build, the review used the resulting archive's own part names.
        // Its event and receipt must both name the result. Never mix in picks
        // or measurements of the parent from earlier in that same attempt.
        let result = turn["result_revision"].as_i64();
        if result.is_none() && tags.is_none() && turn.get("reply").is_some() {
            let earlier = earlier_requests(db, &attempt, &generation)?;
            if !earlier.is_empty() {
                turn["earlier_requests"] = Value::Array(earlier);
            }
        }
        if let (Some(base), Some(identity)) = (base, identity)
            && (result.is_some() || tags.is_some())
        {
            let mut query = db.prepare(
                "SELECT json_extract(e.payload,'$.measurement')
                   FROM events e JOIN attempts a ON a.id=e.attempt_id AND a.session_id=e.session_id
                  WHERE a.id=?1 AND e.kind='progress' AND json_extract(e.payload,'$.stage')='model_reply'
                    AND json_extract(e.payload,'$.input_revision')=a.input_revision
                    AND json_extract(e.payload,'$.measured_preview_id')=?2
                    AND json_extract(e.payload,'$.measurement.revision')=?3
                    AND json_type(e.payload,'$.measurement.ok')='true'
                    AND e.preview_id IS ?4
                  ORDER BY e.id DESC LIMIT 5")?;
            let receipts = query
                .query_map(
                    params![
                        attempt,
                        base,
                        result.or_else(|| turn["base_revision"].as_i64()),
                        result.map(|_| base.as_str())
                    ],
                    |r| crate::store::parse(r.get(0)?),
                )?
                .collect::<rusqlite::Result<Vec<_>>>()?;
            if (!receipts.is_empty() || tags.is_some())
                && let Some(scope) = prior_scope(db, &base, tags.as_deref(), &identity)
            {
                let checked: Vec<_> = receipts
                    .iter()
                    .rev()
                    .filter_map(|receipt| measurement(receipt, &scope))
                    .collect();
                if let Scope::Selected(picks) = scope {
                    turn["picks"] = json!(
                        picks
                            .items
                            .into_iter()
                            .map(|p| p.summary)
                            .collect::<Vec<_>>()
                    );
                }
                if !checked.is_empty() {
                    turn["measurements"] = json!(checked);
                }
            }
        }
        // Older archives can contain a measurement without a prose reply.
        Ok((turn.get("reply").is_some()
            || turn.get("result_revision").is_some()
            || turn.get("measurements").is_some())
        .then_some(turn))
    }
}

// Walk the accepted links, not the chat log. The starting exchange was
// already bound at admission (including the original link of a resumed ask).
// Stop at any non-plain exchange; never jump over it to find older text.
fn earlier_requests(db: &Connection, start: &str, generation: &str) -> Result<Vec<Value>> {
    const MAX_REQUESTS: usize = 3;
    const BYTE_BUDGET: usize = 1024;
    let mut stmt = db.prepare(
        "WITH RECURSIVE thread(id,depth,turn,body) AS (
           VALUES (?1,0,NULL,NULL)
           UNION ALL
           SELECT a.id,h.depth+1,a.input_revision,m.text
             FROM thread h
             JOIN model_turns t ON t.attempt_id=h.id AND t.generation=?2
             JOIN attempts cur ON cur.id=t.attempt_id
             JOIN conversation_source_inputs current ON current.attempt_id=cur.id
             JOIN model_turns prior ON prior.attempt_id=t.previous AND prior.generation=t.generation
             JOIN attempts a ON a.id=prior.attempt_id AND a.session_id=cur.session_id
                  AND a.input_revision+1=cur.input_revision AND a.base_preview_id IS cur.base_preview_id
             JOIN conversation_source_inputs i ON i.attempt_id=a.id
             JOIN conversation_messages m ON m.id=i.message_id AND m.session_id=a.session_id
             JOIN events e ON e.id=prior.reply_event_id AND e.session_id=a.session_id AND e.attempt_id=a.id
                  AND e.preview_id IS NULL AND e.kind='progress' AND json_extract(e.payload,'$.stage')='model_reply'
                  AND json_extract(e.payload,'$.input_revision')=a.input_revision
            WHERE h.depth<?3 AND a.state='completed' AND json_array_length(m.attachments)=0
              AND json_extract(current.context,'$.clarification_of') IS NULL
              AND json_extract(i.context,'$.clarification_of') IS NULL
              AND json_extract(i.context,'$.correction_of') IS NULL
              AND json_extract(i.context,'$.source_commit_id') IS json_extract(current.context,'$.source_commit_id')
              AND m.id=(SELECT max(id) FROM conversation_messages WHERE session_id=a.session_id AND id<current.message_id)
              AND NOT EXISTS (SELECT 1 FROM previews WHERE session_id=a.session_id AND attempt_id=a.id)
         ) SELECT turn,body FROM thread WHERE depth>0 ORDER BY depth",
    )?;
    let mut rows = stmt.query(params![start, generation, MAX_REQUESTS])?;
    let mut requests = Vec::new();
    let mut used = 2; // brackets; budget the escaped UTF-8 actually sent
    while let Some(row) = rows.next()? {
        let item = json!({"turn":row.get::<_,i64>(0)?, "user":row.get::<_,String>(1)?});
        used += item.to_string().len() + usize::from(!requests.is_empty());
        if used > BYTE_BUDGET {
            break; // Never split a dimension, negation or instruction.
        }
        requests.push(item);
    }
    requests.reverse();
    Ok(requests)
}

enum Scope {
    Selected(Picks),
    Reviewed(Vec<String>),
}

// A selected archive has checked numbered references. A reviewed result
// only supplies a checked inventory to resolve names in its own receipts.
fn prior_scope(db: &Connection, base: &str, tags: Option<&str>, identity: &str) -> Option<Scope> {
    let identity: Value = serde_json::from_str(identity).ok()?;
    let (_, index, manifest) = verified_geometry(db, base, &identity).ok()?;
    let names = || {
        let parts = indexed_parts(&index, identity["part_id"].as_str()?).ok()?;
        Some(parts.into_iter().map(str::to_owned).collect())
    };
    let Some(tags) = tags else {
        return Some(Scope::Reviewed(names()?));
    };
    let tags: Vec<Value> = serde_json::from_str(tags).ok()?;
    let picks = if identity["version"] == "fcstd-frozen-v1" {
        Picks::from_geometry(base, &index, &manifest, tags.iter(), names()?)
    } else {
        Picks::resolve(base, &index, &manifest, tags.iter())
    };
    picks.ok().map(Scope::Selected)
}

// Rebuild the wire value from typed fields, never copy arbitrary event payloads.
fn measurement(data: &Value, scope: &Scope) -> Option<Value> {
    let mut result = json!({"tool":data["tool"],"revision":data["revision"],"ok":true});
    match data["tool"].as_str()? {
        "measure_gap" => {
            let Scope::Selected(picks) = scope else {
                return None;
            };
            let [a, b]: [usize; 2] = serde_json::from_value(data["picks"].clone()).ok()?;
            if a == b
                || [a, b].iter().any(|&n| {
                    !matches!(
                        picks.get(n).and_then(|p| p.summary["kind"].as_str()),
                        Some("face" | "edge")
                    )
                })
            {
                return None;
            }
            let points: [[f64; 3]; 2] = serde_json::from_value(data["points_mm"].clone()).ok()?;
            result["picks"] = json!([a, b]);
            result["distance_mm"] = json!(data["distance_mm"].as_f64().filter(|n| *n >= 0.)?);
            result["points_mm"] = json!(points);
        }
        "check_interference" => {
            let [a, b]: [String; 2] = serde_json::from_value(data["parts"].clone()).ok()?;
            let owners = match scope {
                Scope::Selected(picks) => &picks.owners,
                Scope::Reviewed(parts) => parts,
            };
            if a == b || !owners.contains(&a) || !owners.contains(&b) {
                return None;
            }
            let volume = data["volume_mm3"].as_f64().filter(|n| *n >= 0.)?;
            let gap = match data.get("minimum_gap_mm")? {
                Value::Null if volume == 0. => None,
                v => Some(
                    v.as_f64()
                        .filter(|n| *n >= 0. && (volume == 0. || *n == 0.))?,
                ),
            };
            result["parts"] = json!([a, b]);
            result["volume_mm3"] = json!(volume);
            result["minimum_gap_mm"] = json!(gap);
            result["overlap"] = json!(volume > 0.);
        }
        _ => return None,
    }
    Some(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn historical_measurements_are_local_to_their_picks_and_drop_extra_fields() {
        let tag = |part: &str| {
            json!({"preview_id":"parent","source":{"kind":"annotation",
            "annotation":{"text":"private","reference":{"preview_id":"parent",
                "entity_id":part,"kind":"part"}}}})
        };
        let tags = [tag("Body"), tag("Cover")];
        let picks = Picks::from_geometry(
            "parent",
            &json!({}),
            &json!({}),
            tags.iter(),
            vec!["Body".into(), "Cover".into()],
        )
        .unwrap();
        let picks = Scope::Selected(picks);
        let mut data = json!({"tool":"check_interference","ok":true,"revision":2,
            "parts":["Body","Cover"],"volume_mm3":0.0,"minimum_gap_mm":0.0,"overlap":false});
        let expected = data.clone();
        data["source"] = json!("private");
        let result = Scope::Reviewed(vec!["Body".into(), "Cover".into()]);
        assert_eq!(measurement(&data, &result), Some(expected.clone()));
        assert_eq!(measurement(&data, &picks), Some(expected));
        data["parts"][1] = json!("Other");
        assert!(measurement(&data, &picks).is_none());
        assert!(measurement(&data, &result).is_none());
        assert!(
            measurement(
                &json!({"tool":"measure_gap","picks":[1,2],
            "distance_mm":1.0,"points_mm":[[0,0,0],[1,0,0]]}),
                &picks
            )
            .is_none()
        );
    }
}
