//! Reconstruct the request behind a specific, accepted sibling edit. Only
//! explicit answers belong to it. Ordinary neighboring messages do not.
use super::{Connection, Error, OptionalExtension, Result, Value, json, params, store};
use crate::contract::{CLARIFICATION_SCHEMA, ClarificationNeed};

struct Step {
    message: i64,
    text: String,
    marks: Value,
    generation: Option<String>,
    answer_to: Option<String>,
    recovered_revision: Option<i64>,
    restored: bool,
    question: Option<String>,
    after_build: bool,
}

fn stale() -> Error {
    Error::new(
        409,
        "source_correction_stale",
        "无法核对这次修改的原请求和补答。请在原版重新说明完整要求。",
    )
}

pub(super) fn request(
    db: &Connection,
    sid: &str,
    attempt: &str,
    base: &str,
    commit: &str,
    revision: i64,
) -> Result<(Value, Vec<Value>)> {
    let mut query = db.prepare(
        "SELECT m.id, CASE WHEN a.base_preview_id=?3 THEN m.text ELSE '' END,
                CASE WHEN a.base_preview_id=?3 THEN m.attachments ELSE '[]' END,
                t.generation, json_extract(i.context,'$.clarification_of'),
                json_type(i.outcome,'$.question_reauthorized') IS 'true',
                CASE WHEN json_extract(a.checkpoint,'$.schema')=?6
                      AND json_extract(a.checkpoint,'$.need')=?7
                      AND json_extract(a.checkpoint,'$.provider_tool')='ask'
                      AND json_extract(a.checkpoint,'$.message_id')=m.id
                     THEN json_extract(a.checkpoint,'$.question') END,
                json_type(a.checkpoint,'$.after_build_preview_id') IS NOT NULL,
                json_extract(i.outcome,'$.recovered_question_revision')
           FROM attempts a JOIN conversation_source_inputs i ON i.attempt_id=a.id
           JOIN conversation_messages m ON m.id=i.message_id AND m.session_id=a.session_id
           LEFT JOIN model_turns t ON t.attempt_id=a.id
          WHERE a.id=?1 AND a.session_id=?2
            AND a.state='completed' AND a.input_revision=?5
            AND json_extract(i.outcome,'$.status')='accepted'
            AND json_extract(i.outcome,'$.decision')='provider_source'
            AND json_extract(i.outcome,'$.attempt_id')=a.id
            AND json_extract(i.outcome,'$.base_preview_id') IS a.base_preview_id
            AND json_extract(i.context,'$.expected_input_revision')+1=a.input_revision
            AND json_extract(i.context,'$.base_preview_id') IS a.base_preview_id
            AND ((a.base_preview_id=?3 AND json_extract(i.outcome,'$.source_commit_id')=?4
                                      AND json_extract(i.context,'$.source_commit_id')=?4)
              OR (?8 AND json_extract(a.checkpoint,'$.after_build_preview_id')=?3))",
    )?;
    let need = serde_json::to_value(ClarificationNeed::SourceQuestion)?;
    let mut accepted = |id: &str, rev: i64| {
        query
            .query_row(
                params![
                    id,
                    sid,
                    base,
                    commit,
                    rev,
                    CLARIFICATION_SCHEMA,
                    need.as_str(),
                    rev < revision
                ],
                |r| {
                    Ok(Step {
                        message: r.get(0)?,
                        text: r.get(1)?,
                        marks: store::parse(r.get(2)?)?,
                        generation: r.get(3)?,
                        answer_to: r.get(4)?,
                        restored: r.get(5)?,
                        question: r.get(6)?,
                        after_build: r.get(7)?,
                        recovered_revision: r.get(8)?,
                    })
                },
            )
            .optional()?
            .ok_or_else(stale)
    };
    let mut step = accepted(attempt, revision)?;
    let Value::Array(marks) = step.marks.take() else {
        return Err(stale());
    };
    let mut count = marks.len();
    let mut answers = Vec::new();
    let mut rev = revision;
    let mut in_response_to = None;
    while let Some(id) = &step.answer_to {
        // The immutable dispatch names the original ask across failed
        // answers. Never copy a failed draft into the correction history.
        rev = step
            .recovered_revision
            .or_else(|| rev.checked_sub(1))
            .filter(|n| *n > 0 && *n < rev)
            .ok_or_else(stale)?;
        let parent = accepted(id, rev)?;
        let prior = parent.marks.as_array().ok_or_else(stale)?;
        let question = parent
            .question
            .as_deref()
            .filter(|s| !s.trim().is_empty())
            .ok_or_else(stale)?;
        if parent.message >= step.message
            || parent.generation.is_none()
            || step.generation.is_none()
            || (parent.generation != step.generation && !step.restored)
            || prior.len() > count
            || !marks.starts_with(prior)
            || (step.text.trim().is_empty() && count == prior.len())
        {
            return Err(stale());
        }
        if parent.after_build {
            // This ask concerned the newly archived base. Only its question
            // and the answer on this base belong to the edit being corrected.
            if crate::message_source::after_build_commit(db, sid, id, base)?.as_deref()
                != Some(commit)
            {
                return Err(stale());
            }
            in_response_to = Some(question.to_owned());
            break;
        }
        let mut reply = json!({"question":question, "answer":step.text});
        if count > prior.len() {
            reply["added_picks"] = json!(((prior.len() + 1)..=count).collect::<Vec<_>>());
        }
        answers.push(reply);
        count = prior.len();
        step = parent;
    }
    // The host's ask budget already bounds the accepted exchange. Keep the
    // exact request and ordered answers, without replaying any tool transcript.
    let mut redo = json!({"candidate_revision":revision,"request":step.text});
    if let Some(question) = in_response_to {
        redo["in_response_to"] = json!(question);
    }
    if !answers.is_empty() {
        answers.reverse();
        redo["answers"] = json!(answers);
    }
    Ok((redo, marks))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn redo_preserves_authorized_answer_chain() -> Result<()> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(include_str!("../../schema.sql"))?;
        db.execute_batch(
            "INSERT INTO sessions(id,model_uid) VALUES ('s','model');
            INSERT INTO attempts(id,session_id,input_revision,goal,workspace_path,state)
                VALUES ('root','s',1,'build','root','completed');
            INSERT INTO previews VALUES ('base','s','root',1,NULL,'','{}','[]',X'00','hash');",
        )?;
        for (rev, id, text, answer_to, question, generation) in [
            (2, "a", "改这里", None, Some("哪一个面？"), "first"),
            (3, "b", "", Some("a"), Some("加高多少？"), "restored"),
            (4, "c", "2 mm", Some("b"), None, "restored"),
        ] {
            let checkpoint = question.map(|q| {
                json!({"schema":CLARIFICATION_SCHEMA,
                "need":"source_question","provider_tool":"ask","message_id":rev,"question":q})
                .to_string()
            });
            let context = json!({"base_preview_id":"base","source_commit_id":"git",
                "clarification_of":answer_to,"expected_input_revision":rev-1});
            let outcome = json!({"status":"accepted","decision":"provider_source","attempt_id":id,
                "base_preview_id":"base","source_commit_id":"git","question_reauthorized":id=="b"});
            let tags = if id == "a" {
                "[]"
            } else {
                r#"[{"private":"mark"}]"#
            };
            db.execute(
                "INSERT INTO attempts VALUES (?1,'s',?2,'base','edit',?1,?3,'completed')",
                params![id, rev, checkpoint],
            )?;
            db.execute(
                "INSERT INTO conversation_messages VALUES (?1,'s',?2,'hash',?3,?4)",
                params![rev, id, text, tags],
            )?;
            db.execute(
                "INSERT INTO conversation_source_inputs VALUES (?1,?2,?3,?4)",
                params![rev, context.to_string(), outcome.to_string(), id],
            )?;
            db.execute(
                "INSERT INTO model_turns(attempt_id,generation) VALUES (?1,?2)",
                params![id, generation],
            )?;
        }
        let recover = || request(&db, "s", "c", "base", "git", 4);
        let (redo, _) = recover()?;
        assert_eq!(
            redo,
            json!({"candidate_revision":4,"request":"改这里","answers":[
            {"question":"哪一个面？","answer":"","added_picks":[1]},
            {"question":"加高多少？","answer":"2 mm"}]})
        );
        db.execute(
            "UPDATE model_turns SET generation='different' WHERE attempt_id='c'",
            [],
        )?;
        assert_eq!(recover().unwrap_err().code, "source_correction_stale");
        Ok(())
    }
}
