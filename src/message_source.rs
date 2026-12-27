//! Admission of a frozen conversation message to the existing source tool loop.
//! Attachments are evidence from their original versions, never an inferred edit target.
use crate::{
    contract::{ClarificationNeed, ProgressStage, StartAttempt, pending_clarification},
    source_edit::{COMMAND, SourceEvidence, SourceGoal, SourceMessage},
    source_git::source_commit,
    store::{Error, Result, Store, attempt, parse, session},
};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SourceContext {
    pub base_preview_id: Option<String>,
    pub source_commit_id: Option<String>,
    pub expected_input_revision: i64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub clarification_of: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub approved_scope: Option<crate::source_edit::EditScope>,
    // Explicitly redo this child on its original parent. Never infer a tip.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub correction_of: Option<String>,
}

pub(crate) fn decorate(conn: &Connection, mut record: Value) -> Result<Value> {
    let row = conn
        .query_row(
            "SELECT context,outcome FROM conversation_source_inputs WHERE message_id=?1",
            [record["id"].as_i64().ok_or_else(Error::missing)?],
            |row| Ok((parse(row.get(0)?)?, parse(row.get(1)?)?)),
        )
        .optional()?;
    if let Some((context, outcome)) = row {
        // Older HTTP clients did not send a target context. Keep their receipt
        // shape while retaining the private immutable dispatch for supervision.
        if !context.is_null() {
            record["source_context"] = context;
            record["source_dispatch"] = outcome;
        }
    }
    Ok(record)
}
fn evidence(conn: &Connection, attachments: &[Value]) -> Result<Vec<SourceEvidence>> {
    attachments
        .iter()
        .map(|attachment| {
            let id = attachment["preview_id"]
                .as_str()
                .ok_or_else(Error::missing)?;
            let identity = conn
                .query_row(
                    "SELECT cad_identity FROM preview_snapshots WHERE preview_id=?1",
                    [id],
                    |row| parse(row.get(0)?),
                )
                .optional()?;
            Ok(SourceEvidence {
                attachment: SourceEvidence::locator(attachment)?,
                source_commit_id: source_commit(conn, id)?,
                cad_identity: identity,
            })
        })
        .collect()
}

fn goal(
    conn: &Connection,
    sid: &str,
    record: &Value,
    context: &SourceContext,
) -> Result<StartAttempt> {
    let base = context
        .base_preview_id
        .as_deref()
        .filter(|id| !id.is_empty())
        .ok_or_else(|| {
            Error::new(
                422,
                "source_target_required",
                "请先明确选择一个已归档模型版本，再发送建模要求。",
            )
        })?;
    let owned: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM previews WHERE id=?1 AND session_id=?2)",
        params![base, sid],
        |row| row.get(0),
    )?;
    if !owned {
        return Err(Error::reference(
            "Source target must belong to this session",
        ));
    }
    let commit = source_commit(conn, base)?
        .ok_or_else(|| Error::new(422, "source_unavailable", "所选版本没有可核验的归档源码。"))?;
    if context.source_commit_id.as_deref() != Some(&commit) {
        return Err(Error::new(
            422,
            "source_target_mismatch",
            "所选模型与冻结的源码提交不匹配，请重新选择版本。",
        ));
    }
    let attachments = record["attachments"]
        .as_array()
        .ok_or_else(Error::missing)?;
    let source = SourceGoal {
        command: COMMAND.into(),
        source_commit_id: commit,
        edits: Vec::new(),
        text: Some(record["text"].as_str().ok_or_else(Error::missing)?.into()),
        target_pick: None,
        model_intent: None,
        parameter: None,
        message: Some(SourceMessage {
            message_id: record["id"].as_i64().ok_or_else(Error::missing)?,
            attachments: evidence(conn, attachments)?,
        }),
    };
    source.validate()?;
    let input = StartAttempt {
        expected_input_revision: context.expected_input_revision,
        base_preview_id: Some(base.into()),
        goal: serde_json::to_string(&source)?,
    };
    Ok(input)
}

/// A post-build question is about the archive created by the asking attempt.
/// The immutable dispatch decides the capability. A missing source commit on
/// a source build must never turn that build into an imported document.
pub(crate) fn after_build_target(
    conn: &Connection,
    sid: &str,
    question: &str,
    preview: &str,
) -> Result<Option<(String, Option<String>)>> {
    let binding = conn
        .query_row(
            "SELECT json_extract(i.outcome,'$.decision'),c.commit_id,a.base_preview_id
           FROM attempts a JOIN previews p ON p.attempt_id=a.id AND p.session_id=a.session_id
             AND p.input_revision=a.input_revision AND p.base_preview_id IS a.base_preview_id
           LEFT JOIN preview_source_commits c ON c.preview_id=p.id
           JOIN conversation_source_inputs i ON i.attempt_id=a.id
           JOIN conversation_messages m ON m.id=i.message_id AND m.session_id=a.session_id
          WHERE a.session_id=?1 AND a.id=?2 AND a.state='completed' AND p.id=?3
            AND json_extract(a.checkpoint,'$.after_build_preview_id')=p.id
            AND json_extract(a.checkpoint,'$.message_id')=m.id
            AND json_extract(i.outcome,'$.status')='accepted'
            AND json_extract(i.outcome,'$.attempt_id')=a.id
            AND json_extract(i.context,'$.expected_input_revision')+1=a.input_revision
            AND json_extract(i.context,'$.base_preview_id') IS a.base_preview_id
            AND ((json_extract(i.outcome,'$.decision')='provider_source'
                   AND p.source_python<>'' AND c.commit_id IS NOT NULL)
              OR (json_extract(i.outcome,'$.decision')='fcstd_parameter' AND a.goal=?4
                   AND p.source_python='' AND c.commit_id IS NULL
                   AND json_extract(i.outcome,'$.base_preview_id')=a.base_preview_id
                   AND json_type(i.context,'$.source_commit_id')='null'
                   AND json_type(i.outcome,'$.source_commit_id')='null'))",
            params![sid, question, preview, crate::fcstd::GOAL],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, Option<String>>(1)?,
                    row.get::<_, Option<String>>(2)?,
                ))
            },
        )
        .optional()?;
    let Some((decision, commit, parent)) = binding else {
        return Ok(None);
    };
    if decision == "fcstd_parameter" {
        let Some(parent) = parent else {
            return Ok(None);
        };
        // The manifest's base is a CAD identity, not the API preview ID.
        // Check both it and the exact parent FCStd digest. The regular
        // Target::read still verifies the file and geometry before use.
        let frozen: bool = conn.query_row(
            "SELECT EXISTS(
               SELECT 1 FROM previews p JOIN preview_snapshots b ON b.preview_id=p.id
               JOIN snapshot_artifacts original ON original.preview_id=p.id
                 AND original.name=CASE WHEN p.base_preview_id IS NULL THEN 'origin.FCStd' ELSE 'model.FCStd' END
               JOIN preview_snapshots s ON s.preview_id=?3
               JOIN snapshot_artifacts m ON m.preview_id=s.preview_id AND m.name='manifest.json'
                 AND m.sha256=s.manifest_sha256
               JOIN snapshot_artifacts f ON f.preview_id=s.preview_id AND f.name='model.FCStd'
              WHERE p.id=?1 AND p.session_id=?2 AND p.source_python=''
                AND json_extract(b.cad_identity,'$.version')='fcstd-frozen-v1'
                AND json_extract(s.cad_identity,'$.version')='fcstd-frozen-v1'
                AND json_extract(CAST(m.content AS TEXT),'$.source.kind')='frozen_fcstd'
                AND json_extract(CAST(m.content AS TEXT),'$.source.sha256')=f.sha256
                AND json_extract(CAST(m.content AS TEXT),'$.box_edit.parent_sha256')=original.sha256
                AND json_extract(CAST(m.content AS TEXT),'$.box_edit.base')=json_extract(b.cad_identity,'$.preview_id')
                AND json_extract(CAST(m.content AS TEXT),'$.base_preview_id')=json_extract(b.cad_identity,'$.preview_id'))",
            params![parent,sid,preview],|r| r.get(0))?;
        if !frozen {
            return Ok(None);
        }
    }
    Ok(Some((decision, commit)))
}

/// Only source-backed edits can be traced through source corrections.
pub(crate) fn after_build_commit(
    conn: &Connection,
    sid: &str,
    question: &str,
    preview: &str,
) -> Result<Option<String>> {
    Ok(after_build_target(conn, sid, question, preview)?.and_then(|(_, commit)| commit))
}

/// An in-place question preserves pick numbers. After a build, the new
/// geometry starts with no picks and accepts only its own new references.
pub(crate) fn bind_answer(
    conn: &Connection,
    sid: &str,
    question: &str,
    context: &SourceContext,
    marks: &mut Vec<Value>,
) -> Result<usize> {
    let prior = attempt(conn, question)?;
    let current = session(conn, sid)?;
    let built = prior["checkpoint"].get("after_build_preview_id");
    let stale = || {
        Error::new(
            409,
            "source_clarification_stale",
            if built.is_some() {
                "请回到刚生成的版本补答，只勾选该版的标注。"
            } else {
                "请回到原版补答并保留原标注，或明确另发新要求。"
            },
        )
    };
    if pending_clarification(&prior) != Some(ClarificationNeed::SourceQuestion)
        || prior["session_id"] != sid
        || (current["current_attempt_id"] != question
            && current["recoverable_question_id"] != question)
        || current["input_revision"] != context.expected_input_revision
        || built.unwrap_or(&prior["base_preview_id"]).as_str() != context.base_preview_id.as_deref()
        || context.approved_scope.as_ref().is_some_and(|scope| {
            built.is_some() || prior["checkpoint"]["edit_scope"] != json!(scope)
        })
        || context.correction_of.is_some()
    {
        return Err(stale());
    }
    let saved: Value = if let Some(preview) = built {
        let base = preview.as_str().ok_or_else(stale)?;
        let (_, commit) = after_build_target(conn, sid, question, base)?.ok_or_else(stale)?;
        if context.source_commit_id != commit {
            return Err(stale());
        }
        json!([])
    } else {
        conn.query_row(
            "SELECT m.attachments FROM conversation_source_inputs i
         JOIN conversation_messages m ON m.id=i.message_id
         WHERE i.attempt_id=?1 AND m.session_id=?2 AND m.id=?3
            AND json_extract(i.outcome,'$.decision') IN ('provider_source','fcstd_parameter')
            AND json_extract(i.context,'$.base_preview_id') IS ?4
            AND json_extract(i.context,'$.source_commit_id') IS ?5",
            params![
                question,
                sid,
                prior["checkpoint"]["message_id"].as_i64(),
                context.base_preview_id,
                context.source_commit_id
            ],
            |r| parse(r.get(0)?),
        )
        .optional()?
        .ok_or_else(stale)?
    };
    let previous = saved.as_array().ok_or_else(stale)?;
    if context.base_preview_id.is_none() && (!marks.is_empty() || !previous.is_empty()) {
        return Err(stale());
    }
    if marks.is_empty() {
        marks.clone_from(previous);
    } else {
        let prefix = marks.get_mut(..previous.len()).ok_or_else(stale)?;
        for (old, new) in previous.iter().zip(prefix) {
            let (a, b) = (&old["source"], &new["source"]);
            if old["id"] != new["id"]
                || old["preview_id"] != new["preview_id"]
                || a["kind"] != b["kind"]
                || match a["kind"].as_str() {
                    Some("annotation") => a["annotation"] != b["annotation"],
                    Some("edge_loop") => a["ring"] != b["ring"],
                    Some("section_contour") => [
                        "section_id",
                        "revision",
                        "plane",
                        "brep_sha256",
                        "edge_ordinal",
                        "endpoint",
                    ]
                    .iter()
                    .any(|field| a[*field] != b[*field]),
                    Some("view_ink") => a != b,
                    _ => true,
                }
            {
                return Err(stale());
            }
            // The original evidence owns its number, even if the camera moved.
            new.clone_from(old);
        }
    }
    if marks.iter().any(|m| {
        !matches!(
            m["source"]["kind"].as_str(),
            Some("annotation" | "edge_loop" | "section_contour" | "view_ink")
        ) || m["preview_id"].as_str() != context.base_preview_id.as_deref()
    }) {
        return Err(stale());
    }
    Ok(marks.len() - previous.len())
}

// The configured model decides how to use the bound project.
pub(crate) fn accept(
    store: &Store,
    conn: &Connection,
    sid: &str,
    record: &Value,
    context: &SourceContext,
    admission: crate::conversation::MessageAdmission,
    selection: &mut crate::provider::Selection,
) -> Result<()> {
    let marked = record["attachments"] != json!([]);
    let has_input = record["text"]
        .as_str()
        .is_some_and(|s| !s.trim().is_empty())
        || (context.clarification_of.is_some() && marked);
    let base = context.base_preview_id.as_deref();
    // A frozen FCStd is inspectable without an edit target. Target::read still
    // checks the archive identity and grants field edits only for a picked part.
    let imported = base.is_some() && context.source_commit_id.is_none();
    if !has_input
        || (marked && base.is_none())
        || (base.is_none() && context.source_commit_id.is_some())
    {
        return save_dispatch(conn, record, context, &json!({"status":"no_action"}), None);
    }
    if admission.blocked || admission.busy {
        return Err(Error::new(409, "agent_busy", "请等待当前任务结束。"));
    }
    let accepted = if let Some(base) = base {
        let input = if imported {
            crate::fcstd::Target::read(conn, sid, base, &record["attachments"])?;
            StartAttempt {
                expected_input_revision: context.expected_input_revision,
                base_preview_id: Some(base.into()),
                goal: crate::fcstd::GOAL.into(),
            }
        } else {
            goal(conn, sid, record, context)?
        };
        store.start_attempt_in(conn, sid, input, true)?
    } else {
        // Losing focus on an existing part must never start a new root.
        let Some(accepted) = initial_message(store, conn, sid, record, context)? else {
            return save_dispatch(conn, record, context, &json!({"status":"no_action"}), None);
        };
        accepted
    };
    let id = accepted["id"].as_str().ok_or_else(Error::missing)?;
    let mut outcome = json!({
        "status":"accepted","attempt_id":id,
        "decision":if imported { "fcstd_parameter" } else { "provider_source" },
        "base_preview_id":accepted["base_preview_id"],"source_commit_id":context.source_commit_id
    });
    // Record which sources were selected, never private settings text. A
    // replay shows this receipt even if the owner has since cleared them.
    if let Some(sources) = selection.bind_defaults(conn, sid)? {
        outcome["context_sources"] = sources;
    }
    selection.bind_turn(conn, id, record, context, &mut outcome)?;
    if let Some(question) = &context.clarification_of {
        // The original selection and receipts stay on the ask. A new
        // submission replaces any failed claim and requires fresh consent
        // if it, too, fails. A replay never gets this far.
        conn.execute(
            "INSERT OR REPLACE INTO model_question_claims(question_id,answer_id,head_preview_id)
                SELECT ?1,?2,current_preview_id FROM sessions WHERE id=?3",
            params![question, id, sid],
        )?;
    } else {
        conn.execute("DELETE FROM model_questions WHERE session_id=?1", [sid])?;
    }
    save_dispatch(conn, record, context, &outcome, Some(id))
}

pub(crate) fn save_dispatch(
    conn: &Connection,
    record: &Value,
    context: &SourceContext,
    outcome: &Value,
    attempt_id: Option<&str>,
) -> Result<()> {
    conn.execute(
        "INSERT INTO conversation_source_inputs(message_id,context,outcome,attempt_id) VALUES (?1,?2,?3,?4)",
        params![record["id"].as_i64(), serde_json::to_string(context)?, outcome.to_string(), attempt_id],
    )?;
    Ok(())
}

// Only the host records a pause. A late answer cannot advance a different revision.
pub(crate) fn pause_for_answer(
    conn: &Connection,
    accepted: &Value,
    checkpoint: Value,
) -> Result<()> {
    let id = accepted["id"].as_str().ok_or_else(Error::missing)?;
    let sid = accepted["session_id"].as_str().ok_or_else(Error::missing)?;
    let revision = accepted["input_revision"]
        .as_i64()
        .ok_or_else(Error::missing)?;
    crate::store::fence(conn, id, revision, true)?;
    if conn.execute(
        // A generated root still has its build checkpoint. Only replace
        // that checkpoint in the same transaction as this exact preview.
        "UPDATE attempts SET checkpoint=?1 WHERE id=?2 AND
         (checkpoint IS NULL OR (json_extract(checkpoint,'$.schema')=?3 AND EXISTS(
            SELECT 1 FROM previews p JOIN preview_source_commits c ON c.preview_id=p.id
            WHERE p.id=json_extract(?1,'$.after_build_preview_id') AND p.attempt_id=?2
            AND p.session_id=?4 AND p.input_revision=?5)))",
        params![
            checkpoint.to_string(),
            id,
            crate::source_project::MANAGED_ROOT,
            sid,
            revision
        ],
    )? != 1
    {
        return Err(Error::new(
            409,
            "source_clarification_stale",
            "请刷新并核对当前会话的追问。",
        ));
    }
    let clarification = json!({"need": checkpoint["need"]});
    crate::store::event(
        conn,
        sid,
        id,
        None,
        "progress",
        json!({
            "stage":ProgressStage::ModelReply, "message":checkpoint["question"],
            "clarification":clarification, "input_revision":revision,
        }),
    )?;
    crate::store::finish_attempt_as(conn, id, sid, "completed", "awaiting_input")
}

// Both root paths require a session without an archived model, a target or
// annotations. A file build is a separate action, never a planner input.
fn empty_initial_target(
    conn: &Connection,
    sid: &str,
    record: &Value,
    context: &SourceContext,
) -> Result<bool> {
    if record["attachments"]
        .as_array()
        .is_none_or(|items| !items.is_empty())
        || context.base_preview_id.is_some()
        || context.source_commit_id.is_some()
    {
        return Ok(false);
    }
    let current = session(conn, sid)?;
    let has_previews: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM previews WHERE session_id=?1)
             OR EXISTS(SELECT 1 FROM project_sessions m JOIN projects p USING(project_id)
                       WHERE m.session_id=?1 AND json_extract(p.start,'$.kind')='archive')",
        [sid],
        |row| row.get(0),
    )?;
    if has_previews || !current["current_preview_id"].is_null() {
        return Ok(false);
    }
    if let Some(id) = current["current_attempt_id"].as_str() {
        let prior = attempt(conn, id)?;
        if prior["goal"]
            .as_str()
            .and_then(crate::project_dialogue::ProjectDialogue::read)
            .is_none()
            && (current["state"] == "running" || pending_clarification(&prior).is_some())
        {
            return Ok(false);
        }
    }
    Ok(true)
}

// Called only after the exact file version was bound in this transaction.
// A data-only import bypasses both the model planner and the source checkpoint.
pub(crate) fn accept_file(
    store: &Store,
    conn: &Connection,
    sid: &str,
    record: &Value,
    context: &SourceContext,
    admission: crate::conversation::MessageAdmission,
    file: crate::message_files::BoundFile,
) -> Result<()> {
    if admission.blocked || admission.busy {
        return Err(Error::new(409, "agent_busy", "请等待当前任务结束。"));
    }
    let stale = || {
        Error::new(
            409,
            "revision_conflict",
            "请刷新并确认当前会话尚无模型或指定起点。",
        )
    };
    let current = session(conn, sid)?;
    let revision = context.expected_input_revision;
    // A conversation can have many attempts before the first archive. Never
    // supersede one, or replace a reserved source-copy start with a file.
    // At revision zero prepare_copy has already verified its exact receipt.
    if current["input_revision"].as_i64() != Some(revision)
        || current["state"] != "idle"
        || (revision > 0
            && conn.query_row(
                "SELECT EXISTS(SELECT 1 FROM session_source_starts WHERE session_id=?1)",
                [sid],
                |row| row.get::<_, bool>(0),
            )?)
        || !empty_initial_target(conn, sid, record, context)?
    {
        return Err(stale());
    }
    let (accepted, decision) = match file {
        crate::message_files::BoundFile::Source(root) => {
            let message = record["id"].as_i64().ok_or_else(Error::missing)?;
            let accepted = store
                .enqueue_initial_message(conn, sid, message, None)?
                .ok_or_else(stale)?;
            root.freeze(conn, accepted["id"].as_str().ok_or_else(Error::missing)?)?;
            (accepted, "freecad_file")
        }
        crate::message_files::BoundFile::FrozenFcstd => {
            let accepted = store.start_attempt_in(
                conn,
                sid,
                StartAttempt {
                    expected_input_revision: revision,
                    base_preview_id: None,
                    goal: "导入只读 FreeCAD 几何".into(),
                },
                true,
            )?;
            (accepted, "fcstd_import")
        }
    };
    let id = accepted["id"].as_str().ok_or_else(Error::missing)?;
    save_dispatch(
        conn,
        record,
        context,
        &json!({
            "status":"accepted","attempt_id":id,"decision":decision,
            "base_preview_id":null,"source_commit_id":null
        }),
        Some(id),
    )
}

fn initial_message(
    store: &Store,
    conn: &Connection,
    sid: &str,
    record: &Value,
    context: &SourceContext,
) -> Result<Option<Value>> {
    if record["text"]
        .as_str()
        .is_none_or(|text| text.trim().is_empty())
        || !empty_initial_target(conn, sid, record, context)?
    {
        return Ok(None);
    }
    let current = session(conn, sid)?;
    if current["input_revision"].as_i64() != Some(context.expected_input_revision) {
        return Err(Error::new(
            409,
            "revision_conflict",
            "Read the session again before starting another attempt",
        ));
    }
    if let Some(id) = &context.clarification_of {
        let prior = attempt(conn, id)?;
        if (current["current_attempt_id"] != *id && current["recoverable_question_id"] != *id)
            || prior["session_id"] != sid
            || prior["goal"]
                .as_str()
                .and_then(crate::project_dialogue::ProjectDialogue::read)
                .is_none()
            || pending_clarification(&prior) != Some(ClarificationNeed::SourceQuestion)
        {
            return Err(Error::new(
                409,
                "source_clarification_stale",
                "Initial project clarification belongs to another attempt",
            ));
        }
    }
    store.enqueue_initial_message(
        conn,
        sid,
        record["id"].as_i64().ok_or_else(Error::missing)?,
        context.clarification_of.as_deref(),
    )
}
