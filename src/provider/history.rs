//! A turn may refer to the immediately preceding completed exchange. This is
//! conversational context only. Never use history to choose the edit target.
use super::Selection;
use crate::{
    message_source::SourceContext,
    snapshot::hash,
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
    ) -> Result<()> {
        let generation = self.generation();
        let previous: Option<String> = if context.correction_of.is_some() {
            None
        } else if let Some(question) = &context.clarification_of {
            // Explicit answers continue the question, including its original
            // adjacent-turn reference. They never start a new history search.
            db.query_row(
                "SELECT previous FROM model_turns WHERE attempt_id=?1",
                [question],
                |r| r.get(0),
            )?
        } else {
            db.query_row(
                "SELECT t.attempt_id
                   FROM attempts a JOIN model_turns t ON t.attempt_id=a.id
                   JOIN conversation_source_inputs i ON i.attempt_id=a.id
                  WHERE a.session_id=(SELECT session_id FROM attempts WHERE id=?1)
                    AND a.input_revision=?2 AND a.state='completed' AND t.generation=?3
                    AND i.message_id=(SELECT id FROM conversation_messages
                        WHERE session_id=a.session_id AND id<?4 ORDER BY id DESC LIMIT 1)
                    AND ((t.reply_event_id IS NOT NULL AND a.base_preview_id IS ?5)
                      OR EXISTS (SELECT 1 FROM previews p WHERE p.id=?5 AND p.attempt_id=a.id))",
                params![
                    id,
                    context.expected_input_revision,
                    generation,
                    message["id"].as_i64().ok_or_else(Error::missing)?,
                    context.base_preview_id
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
        Ok(db.query_row(
            "SELECT a.input_revision, m.text, json_extract(e.payload,'$.message'),
                    p.input_revision, result.input_revision
               FROM model_turns t JOIN attempts current ON current.id=t.attempt_id
               JOIN model_turns prior ON prior.attempt_id=t.previous
               JOIN attempts a ON a.id=prior.attempt_id AND a.session_id=current.session_id
               JOIN conversation_source_inputs i ON i.attempt_id=a.id
               JOIN conversation_messages m ON m.id=i.message_id AND m.session_id=a.session_id
               LEFT JOIN previews p ON p.id=a.base_preview_id
               LEFT JOIN previews result ON result.id=current.base_preview_id AND result.attempt_id=a.id
               LEFT JOIN events e ON e.id=prior.reply_event_id AND e.attempt_id=a.id
              WHERE t.attempt_id=?1 AND t.generation=?2 AND a.state='completed'
                AND ((a.base_preview_id IS current.base_preview_id AND e.id IS NOT NULL)
                  OR result.id IS NOT NULL)",
            params![id,self.generation()],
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
                Ok(v)
            },
        ).optional()?)
    }
}
