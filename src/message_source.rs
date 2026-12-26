//! Admission of a frozen conversation message to the existing source tool loop.
//! Attachments are evidence from their original versions, never an inferred edit target.
use crate::{
    contract::{
        CLARIFICATION_SCHEMA, ClarificationNeed, ProgressStage, StartAttempt, pending_clarification,
    },
    project_dialogue::{ProjectAction, ProjectDecisionInput, ProjectDialogue},
    provider::initial::InitialPlan,
    source_edit::{COMMAND, SourceEvidence, SourceGoal, SourceMessage, SourceMessageClarification},
    source_git::source_commit,
    store::{Error, Result, Store, attempt, parse, session},
};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

pub(crate) const LOCAL_INITIAL: &str = "square-washer-v1";

pub(crate) fn local_recipe(name: &str) -> bool {
    matches!(name, LOCAL_INITIAL | crate::rect_pocket::CREATE_KIND)
}

fn pocket_plan(text: &str, known: Option<&Value>) -> Result<InitialPlan> {
    use crate::rect_pocket::dimensions::{Dimensions, FIELDS};
    let prior = known
        .map(|v| serde_json::from_value(v["dims100"].clone()))
        .transpose()?;
    let dims = Dimensions::parse(text, prior)?;
    if let Some(binding) = dims.binding()? {
        return Ok(InitialPlan::Pocket(binding));
    }
    let names = dims
        .missing()
        .into_iter()
        .map(|i| FIELDS[i].1)
        .collect::<Vec<_>>();
    Ok(InitialPlan::Ask {
        known: json!({"dims100":dims}),
        missing: dims.pending(),
        question: format!("请补充{}（毫米）。", names.join("、")),
    })
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SourceContext {
    pub base_preview_id: Option<String>,
    pub source_commit_id: Option<String>,
    pub expected_input_revision: i64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub clarification_of: Option<String>,
    // Explicitly redo this child on its original parent. Never infer a tip.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub correction_of: Option<String>,
}

pub(crate) fn decorate(conn: &Connection, mut record: Value) -> Result<Value> {
    let row = conn
        .query_row(
            "SELECT i.context,i.outcome,t.request_id,t.root_message_id
             FROM conversation_source_inputs i LEFT JOIN pcb_trials t ON t.message_id=i.message_id
             WHERE i.message_id=?1",
            [record["id"].as_i64().ok_or_else(Error::missing)?],
            |row| {
                Ok((
                    parse(row.get(0)?)?,
                    parse(row.get(1)?)?,
                    row.get::<_, Option<String>>(2)?,
                    row.get::<_, Option<i64>>(3)?,
                ))
            },
        )
        .optional()?;
    if let Some((context, outcome, request, root)) = row {
        if let Some(request) = request {
            record["pcb_trial"] = json!({"request_id":request,"root_message_id":root});
        }
        // Older HTTP clients did not send a target context. Keep their receipt
        // shape while retaining the private immutable dispatch for supervision.
        if !context.is_null() {
            if outcome["decision"] == "local_initial" {
                record["local_initial"] =
                    json!(outcome["recipe"].as_str().unwrap_or(LOCAL_INITIAL));
            }
            record["source_context"] = context;
            record["source_dispatch"] = outcome;
        }
    }
    Ok(record)
}

// This is an explicit local policy, not a classifier for arbitrary conversation.
fn modelling_request(text: &str, answering: bool) -> bool {
    let text = text.trim().trim_end_matches(['。', '.']);
    let command = text.trim_start_matches(['把', '将']);
    crate::source_scope::strip_bore_scope(text).is_some()
        || matches!(text, "四个都改" | "只改这个" | "只改这个孔")
        || text.starts_with("只改这个孔，")
        || text.starts_with("只改这个，")
        || ["开口半径改为", "通孔半径改为"]
            .iter()
            .any(|prefix| command.starts_with(prefix))
        || matches!(text, "请修改标注的模型" | "请调整标注处" | "请把孔改一下")
        || (answering
            && text
                .strip_suffix("mm")
                .is_some_and(|value| value.trim().parse::<f64>().is_ok_and(f64::is_finite)))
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
                attachment: attachment.clone(),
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
    require_annotation: bool,
) -> Result<(StartAttempt, SourceGoal)> {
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
    let current = session(conn, sid)?;
    let clarification = context
        .clarification_of
        .as_deref()
        .map(|id| {
            let prior = attempt(conn, id)?;
            let prior_goal = prior["goal"].as_str().and_then(SourceGoal::read);
            let need = pending_clarification(&prior).filter(|need| need.is_source());
            if current["current_attempt_id"] != id
                || prior["session_id"] != sid
                || prior["base_preview_id"] != base
                || need.is_none()
                || prior_goal
                    .as_ref()
                    .is_none_or(|goal| goal.source_commit_id != commit || goal.message.is_none())
            {
                return Err(Error::new(
                    409,
                    "source_clarification_stale",
                    "追问已过期或属于另一源码版本，请重新说明建模要求。",
                ));
            }
            let previous = prior_goal.ok_or_else(Error::missing)?;
            let mut text = previous.text.ok_or_else(Error::missing)?;
            if need != Some(ClarificationNeed::SourceQuestion)
                && !need.is_some_and(crate::contract::ClarificationNeed::is_parameter_question)
                && text
                    .trim()
                    .trim_end_matches(['。', '.'])
                    .strip_suffix("mm")
                    .is_some_and(|value| value.trim().parse::<f64>().is_ok_and(f64::is_finite))
                && let Some(original) = previous.message.and_then(|message| message.clarification)
                && Some(original.need) == need
            {
                text = original.text;
            }
            Ok(SourceMessageClarification {
                attempt_id: id.into(),
                need: need.unwrap(),
                text,
            })
        })
        .transpose()?;
    let attachments = record["attachments"]
        .as_array()
        .ok_or_else(Error::missing)?;
    if require_annotation
        && clarification.is_none()
        && !attachments
            .iter()
            .any(|item| item["source"]["kind"] == "annotation")
    {
        return Err(Error::new(
            422,
            "source_reference_required",
            "首条标注建模要求需要至少一个已勾选的模型标注。",
        ));
    }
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
            clarification,
        }),
    };
    source.validate()?;
    let input = StartAttempt {
        expected_input_revision: context.expected_input_revision,
        base_preview_id: Some(base.into()),
        goal: serde_json::to_string(&source)?,
    };
    Ok((input, source))
}

/// Carry the old numbered selection across ask. A text-only response inherits
/// the saved references. A visible extra pick may only extend that same revision.
pub(crate) fn bind_answer(
    conn: &Connection,
    sid: &str,
    question: &str,
    context: &SourceContext,
    marks: &mut Vec<Value>,
) -> Result<usize> {
    let stale = || {
        Error::new(
            409,
            "source_clarification_stale",
            "请回到原版补答并保留原标注，或明确另发新要求。",
        )
    };
    let prior = attempt(conn, question)?;
    let current = session(conn, sid)?;
    if pending_clarification(&prior) != Some(ClarificationNeed::SourceQuestion)
        || prior["session_id"] != sid
        || current["current_attempt_id"] != question
        || current["input_revision"] != context.expected_input_revision
        || prior["input_revision"] != context.expected_input_revision
        || prior["base_preview_id"].as_str() != context.base_preview_id.as_deref()
        || context.correction_of.is_some()
    {
        return Err(stale());
    }
    let saved: Value = conn
        .query_row(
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
        .ok_or_else(stale)?;
    let previous = saved.as_array().ok_or_else(stale)?;
    if context.base_preview_id.is_none() && (!marks.is_empty() || !previous.is_empty()) {
        return Err(stale());
    }
    if marks.is_empty() {
        marks.clone_from(previous);
    } else if marks.len() < previous.len()
        || previous.iter().zip(marks.iter()).any(|(a, b)| {
            a["id"] != b["id"] || a["source"]["annotation"] != b["source"]["annotation"]
        })
    {
        return Err(stale());
    }
    if marks.iter().any(|m| {
        m["source"]["kind"] != "annotation"
            || m["preview_id"].as_str() != context.base_preview_id.as_deref()
    }) {
        return Err(stale());
    }
    Ok(marks.len() - previous.len())
}

// A configured model, not the replay command grammar, chooses whether
// this request needs to read or edit the selected project.
pub(crate) fn accept_managed(
    store: &Store,
    conn: &Connection,
    sid: &str,
    record: &Value,
    context: &SourceContext,
    admission: crate::conversation::MessageAdmission,
) -> Result<()> {
    let has_input = record["text"]
        .as_str()
        .is_some_and(|s| !s.trim().is_empty())
        || (context.clarification_of.is_some() && record["attachments"] != json!([]));
    if let Some(base) = context.base_preview_id.as_deref()
        && context.source_commit_id.is_none()
        && record["attachments"] != json!([])
        && has_input
    {
        if admission.blocked || admission.busy {
            return Err(Error::new(409, "agent_busy", "请等待当前任务结束。"));
        }
        crate::fcstd_box::Target::read(conn, sid, base, &record["attachments"])?;
        let accepted = store.start_attempt_in(
            conn,
            sid,
            StartAttempt {
                expected_input_revision: context.expected_input_revision,
                base_preview_id: Some(base.into()),
                goal: crate::fcstd_box::GOAL.into(),
            },
            true,
        )?;
        let id = accepted["id"].as_str().ok_or_else(Error::missing)?;
        return save_dispatch(
            conn,
            record,
            context,
            &json!({
                "status":"accepted","attempt_id":id,"decision":"fcstd_parameter",
                "base_preview_id":base,"source_commit_id":null
            }),
            Some(id),
        );
    }
    if context.base_preview_id.is_some() != context.source_commit_id.is_some()
        || (record["attachments"] != json!([]) && context.base_preview_id.is_none())
        || !has_input
    {
        return save_dispatch(conn, record, context, &json!({"status":"no_action"}), None);
    }
    if admission.blocked || admission.busy {
        return Err(Error::new(409, "agent_busy", "请等待当前任务结束。"));
    }
    let accepted = if context.base_preview_id.is_none() {
        // Reuse the empty-session, project origin, revision and question fences.
        // Losing focus on an existing part must never start a new root.
        let Some(accepted) = initial_message(store, conn, sid, record, Some(context), false)?
        else {
            return save_dispatch(conn, record, context, &json!({"status":"no_action"}), None);
        };
        accepted
    } else {
        let (input, _) = goal(conn, sid, record, context, false)?;
        store.start_attempt_in(conn, sid, input, true)?
    };
    let id = accepted["id"].as_str().ok_or_else(Error::missing)?;
    save_dispatch(
        conn,
        record,
        context,
        &json!({
            "status":"accepted","attempt_id":id,"decision":"provider_source",
            "base_preview_id":accepted["base_preview_id"],"source_commit_id":context.source_commit_id
        }),
        Some(id),
    )
}

pub(crate) fn accept(
    store: &Store,
    conn: &Connection,
    sid: &str,
    record: &Value,
    context: &SourceContext,
    admission: crate::conversation::MessageAdmission,
    remote: Option<&crate::remote_worker::RemoteMode>,
) -> Result<()> {
    let text = record["text"].as_str().unwrap_or("");
    let answering = context.clarification_of.is_some();
    let request = modelling_request(text, answering);
    let tagged = record["attachments"]
        .as_array()
        .is_some_and(|items| !items.is_empty());
    let online = remote.is_some()
        && admission.source_enabled
        && !tagged
        && context.base_preview_id.is_some()
        && text.len() <= 2048;
    let local_request = remote
        .filter(|_| !online && context.base_preview_id.is_some())
        .and_then(|mode| {
            use crate::remote_worker::WasherRequest;
            if mode.local_initial
                && !admission.source_enabled
                && !tagged
                && text.len() <= 2048
                && let Some(value) = crate::provider::local_side_target(text)
            {
                return Some(WasherRequest::Side(value));
            }
            let hole = WasherRequest::from_diameter_text(text, answering, tagged)?;
            Some(match (hole, mode.initial_decision.as_deref()) {
                (WasherRequest::Diameter(mm), Some(program)) if request && tagged => {
                    WasherRequest::Offline(program, mm)
                }
                (hole, _) => hole,
            })
        });
    let initial = if admission.initial_enabled {
        initial_message(store, conn, sid, record, Some(context), admission.blocked)?
    } else {
        None
    };
    let (outcome, attempt_id) = if let Some(accepted) = initial {
        let id = accepted["id"]
            .as_str()
            .ok_or_else(Error::missing)?
            .to_owned();
        (
            json!({"status":"accepted", "attempt_id":id,
            "base_preview_id":null, "source_commit_id":null}),
            Some(id),
        )
    } else if local_request.is_some() || online {
        let (input, source) = goal(conn, sid, record, context, false)?;
        let prior = source
            .message
            .as_ref()
            .and_then(|m| m.clarification.as_ref());
        let answering_provider = prior.is_some_and(|q| q.need.is_parameter_question());
        let base = input
            .base_preview_id
            .as_deref()
            .ok_or_else(Error::missing)?;
        let pocket = online && crate::remote_worker::pocket::selected(conn, base)?.is_some();
        let selected = if pocket {
            None
        } else {
            crate::remote_worker::washer_base(store, conn, base, Some(&source))?
        };
        // The composer also links new commands to the pending question.
        // Only a named target with units stands alone. A scalar stays
        // bound to the question even when this tab has no model access.
        let local = local_request.filter(|r| !answering_provider || r.is_named_command());
        match (selected, local) {
            (Some(washer), Some(request)) => {
                let id = crate::remote_worker::accept_washer(
                    store, conn, sid, input, source, washer, request,
                )?;
                (
                    json!({"status":"accepted","attempt_id":id,"base_preview_id":context.base_preview_id,"source_commit_id":context.source_commit_id}),
                    Some(id),
                )
            }
            (target, None)
                if online
                    && (target.is_some() || pocket)
                    && (prior.is_none() || answering_provider) =>
            {
                if admission.blocked {
                    return Err(Error::new(409, "agent_busy", "请等待当前任务结束。"));
                }
                let accepted = store.start_attempt_in(conn, sid, input, true)?;
                let id = accepted["id"]
                    .as_str()
                    .ok_or_else(Error::missing)?
                    .to_owned();
                (
                    json!({"status":"accepted", "attempt_id":id, "decision":"provider_parameter",
                    "base_preview_id":context.base_preview_id, "source_commit_id":context.source_commit_id}),
                    Some(id),
                )
            }
            _ => (json!({"status":"no_action"}), None),
        }
    } else if remote.is_some() || !admission.source_enabled {
        (json!({"status":"disabled"}), None)
    } else if !request {
        (json!({"status":"no_action"}), None)
    } else {
        if admission.busy {
            return Err(Error::new(
                409,
                "agent_busy",
                "Agent 正在执行或清理，请稍后重发。",
            ));
        }
        let (input, source) = goal(conn, sid, record, context, true)?;
        let accepted = store.start_attempt_in(conn, sid, input, true)?;
        let id = accepted["id"]
            .as_str()
            .ok_or_else(Error::missing)?
            .to_owned();
        (
            json!({"status":"accepted", "attempt_id":id,
            "base_preview_id":accepted["base_preview_id"], "source_commit_id":source.source_commit_id}),
            Some(id),
        )
    };
    save_dispatch(conn, record, context, &outcome, attempt_id.as_deref())
}

fn save_dispatch(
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

pub(crate) fn local_unavailable() -> Error {
    Error::new(
        409,
        "local_initial_unavailable",
        "本地首件需要空白项目和单独的本地建模请求。请刷新会话并核对建模方式。",
    )
}

// The session poll and the writer transaction use the same admission rule.
// A cleared selection never makes an existing project into a blank one.
pub(crate) fn local_target(
    conn: &Connection,
    sid: &str,
    current: &Value,
) -> Result<Option<String>> {
    let checkpoint = &current["checkpoint"];
    if current["state"] == "running"
        || !current["current_preview_id"].is_null()
        || (checkpoint["schema"] == CLARIFICATION_SCHEMA
            && !checkpoint["local_initial"]
                .as_str()
                .is_some_and(local_recipe))
        || crate::step_import::status(conn, sid)?.is_some()
        || crate::remote_worker::pending(conn, sid)?
    {
        return Ok(None);
    }
    Ok(conn.query_row(
        "SELECT p.project_id FROM project_sessions m JOIN projects p USING(project_id)
         WHERE m.session_id=?1 AND json_extract(p.start,'$.kind')='blank'
           AND NOT EXISTS(SELECT 1 FROM project_sessions s JOIN previews v ON v.session_id=s.session_id
                          WHERE s.project_id=m.project_id)",
        [sid], |row| row.get(0),
    ).optional()?)
}

fn stale_local_question() -> Error {
    Error::new(
        409,
        "source_clarification_stale",
        "请返回原项目和会话，刷新后再补充当前本地首件追问所缺的尺寸。",
    )
}

// A scalar is meaningful only for this exact, completed local question.
// Validate its original empty source and message as well as the live pointer.
fn local_known<'a>(
    conn: &Connection,
    sid: &str,
    project: &str,
    current: &'a Value,
    context: &SourceContext,
    recipe: &str,
) -> Result<Option<&'a Value>> {
    let checkpoint = &current["checkpoint"];
    let Some(id) = context.clarification_of.as_deref() else {
        return if checkpoint["local_initial"]
            .as_str()
            .is_some_and(local_recipe)
        {
            Err(stale_local_question())
        } else {
            Ok(None)
        };
    };
    if current["current_attempt_id"] != id
        || checkpoint["local_initial"] != recipe
        || checkpoint["project_id"] != project
    {
        return Err(stale_local_question());
    }
    let prior = attempt(conn, id)?;
    let goal = prior["goal"]
        .as_str()
        .and_then(ProjectDialogue::read)
        .ok_or_else(stale_local_question)?;
    if prior["session_id"] != sid
        || prior["input_revision"] != current["input_revision"]
        || !prior["base_preview_id"].is_null()
        || !pending_clarification(&prior).is_some_and(ClarificationNeed::is_initial_project)
    {
        return Err(stale_local_question());
    }
    let origin = SourceContext {
        base_preview_id: None,
        source_commit_id: None,
        expected_input_revision: context
            .expected_input_revision
            .checked_sub(1)
            .ok_or_else(stale_local_question)?,
        clarification_of: goal.clarification_of,
        correction_of: None,
    };
    let text: String = conn.query_row(
        "SELECT m.text FROM conversation_messages m JOIN conversation_source_inputs i ON i.message_id=m.id
         WHERE m.id=?1 AND m.session_id=?2 AND m.attachments='[]' AND i.attempt_id=?3 AND i.context=?4
           AND json_extract(i.outcome,'$.decision')='local_initial'",
        params![goal.message_id, sid, id, serde_json::to_string(&origin)?], |row| row.get(0),
    ).optional()?.ok_or_else(stale_local_question)?;
    if checkpoint["message_sha256"] != crate::snapshot::hash(text.as_bytes()) {
        return Err(stale_local_question());
    }
    Ok(Some(&checkpoint["known_mm"]))
}

pub(crate) fn accept_local(
    store: &Store,
    conn: &Connection,
    sid: &str,
    record: &Value,
    context: &SourceContext,
    recipe: &str,
) -> Result<()> {
    let current = session(conn, sid)?;
    if current["input_revision"].as_i64() != Some(context.expected_input_revision) {
        return Err(Error::new(
            409,
            "revision_conflict",
            "会话已更新，请刷新后再发送。",
        ));
    }
    let project = local_target(conn, sid, &current)?.ok_or_else(local_unavailable)?;
    let known = local_known(conn, sid, &project, &current, context, recipe)?;
    let text = record["text"].as_str().ok_or_else(Error::missing)?;
    let plan = match recipe {
        crate::rect_pocket::CREATE_KIND => pocket_plan(text, known)?,
        LOCAL_INITIAL => crate::provider::initial::local_plan(text, known)?,
        _ => return Err(local_unavailable()),
    };
    let message = record["id"].as_i64().ok_or_else(Error::missing)?;
    let accepted = store
        .enqueue_initial_message(conn, sid, message, false, None)?
        .ok_or_else(local_unavailable)?;
    let goal = accepted["goal"]
        .as_str()
        .and_then(ProjectDialogue::read)
        .ok_or_else(stale_local_question)?;
    if goal.message_id != message || goal.clarification_of != context.clarification_of {
        return Err(stale_local_question());
    }
    let id = accepted["id"].as_str().ok_or_else(Error::missing)?;
    let mut outcome = json!({"status":"accepted", "attempt_id":id, "decision":"local_initial",
        "base_preview_id":null, "source_commit_id":null});
    if recipe == crate::rect_pocket::CREATE_KIND {
        outcome["recipe"] = json!(recipe);
    }
    if let InitialPlan::Ask {
        question, missing, ..
    } = &plan
    {
        outcome["question"] = json!(question);
        outcome["missing"] = json!(missing);
    }
    apply_initial(
        store,
        conn,
        &accepted,
        plan,
        InitialOrigin::Local {
            recipe,
            project: &project,
            text,
        },
    )?;
    save_dispatch(conn, record, context, &outcome, Some(id))
}

pub(crate) enum InitialOrigin<'a> {
    Local {
        recipe: &'a str,
        project: &'a str,
        text: &'a str,
    },
    Model(&'static str),
}

// Freeze either producer in the same transaction as its originating decision.
pub(crate) fn apply_initial(
    store: &Store,
    conn: &Connection,
    accepted: &Value,
    plan: InitialPlan,
    origin: InitialOrigin<'_>,
) -> Result<()> {
    let id = accepted["id"].as_str().ok_or_else(Error::missing)?;
    let revision = accepted["input_revision"]
        .as_i64()
        .ok_or_else(Error::missing)?;
    match plan {
        InitialPlan::Pocket(binding) => {
            crate::remote_worker::queue_pocket(conn, id, revision, &binding)?
        }
        InitialPlan::Create(dimensions) => crate::remote_worker::queue_initial(
            store,
            conn,
            id,
            ProjectDecisionInput {
                input_revision: revision,
                decision: ProjectAction::Create { dimensions },
            },
        )?,
        InitialPlan::Ask {
            known,
            missing,
            question,
        } => {
            // Only a validated plan can supply a tailored question. Keep the
            // generic Agent event endpoint restricted to fixed questions.
            let need = ClarificationNeed::InitialProjectDimensions;
            let mut checkpoint = json!({"schema":CLARIFICATION_SCHEMA, "need":need,
                "known_mm":known, "missing":missing, "question":question});
            match origin {
                InitialOrigin::Local {
                    recipe,
                    project,
                    text,
                } => {
                    checkpoint["local_initial"] = json!(recipe);
                    checkpoint["project_id"] = json!(project);
                    checkpoint["message_sha256"] = json!(crate::snapshot::hash(text.as_bytes()));
                }
                InitialOrigin::Model(tool) => checkpoint["provider_tool"] = json!(tool),
            }
            pause_for_answer(conn, accepted, checkpoint)?;
        }
    }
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
        "UPDATE attempts SET checkpoint=?1 WHERE id=?2 AND checkpoint IS NULL",
        params![checkpoint.to_string(), id],
    )? != 1
    {
        return Err(stale_local_question());
    }
    let mut clarification = json!({"need": checkpoint["need"]});
    if let Some(missing) = checkpoint.get("missing") {
        clarification["missing"] = missing.clone();
    }
    crate::store::event(
        conn,
        sid,
        id,
        None,
        "progress",
        json!({
            "stage":ProgressStage::ScriptedReply, "message":checkpoint["question"],
            "clarification":clarification, "input_revision":revision,
        }),
    )?;
    crate::store::finish_attempt_as(conn, id, sid, "completed", "awaiting_input")
}

// Both root paths require a genuinely empty session, without a target or
// annotations. A file build is a separate action, never a planner input.
fn empty_initial_target(
    conn: &Connection,
    sid: &str,
    record: &Value,
    context: Option<&SourceContext>,
) -> Result<bool> {
    if record["attachments"]
        .as_array()
        .is_none_or(|items| !items.is_empty())
        || context.is_some_and(|context| {
            context.base_preview_id.is_some() || context.source_commit_id.is_some()
        })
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
    let stale = || Error::new(409, "revision_conflict", "请在未建模的空白会话中构建首版。");
    if session(conn, sid)?["input_revision"] != 0
        || !empty_initial_target(conn, sid, record, Some(context))?
    {
        return Err(stale());
    }
    let (accepted, decision) = match file {
        crate::message_files::BoundFile::Source(root) => {
            let message = record["id"].as_i64().ok_or_else(Error::missing)?;
            let accepted = store
                .enqueue_initial_message(conn, sid, message, false, None)?
                .ok_or_else(stale)?;
            root.freeze(conn, accepted["id"].as_str().ok_or_else(Error::missing)?)?;
            (accepted, "freecad_file")
        }
        crate::message_files::BoundFile::FrozenFcstd => {
            let accepted = store.start_attempt_in(
                conn,
                sid,
                StartAttempt {
                    expected_input_revision: 0,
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
    context: Option<&SourceContext>,
    blocked: bool,
) -> Result<Option<Value>> {
    if record["text"]
        .as_str()
        .is_none_or(|text| text.trim().is_empty())
        || !empty_initial_target(conn, sid, record, context)?
    {
        return Ok(None);
    }
    let current = session(conn, sid)?;
    if current["checkpoint"]["local_initial"]
        .as_str()
        .is_some_and(local_recipe)
    {
        return Err(stale_local_question());
    }
    if let Some(context) = context {
        if current["input_revision"].as_i64() != Some(context.expected_input_revision) {
            return Err(Error::new(
                409,
                "revision_conflict",
                "Read the session again before starting another attempt",
            ));
        }
        if let Some(id) = &context.clarification_of {
            let prior = attempt(conn, id)?;
            if current["current_attempt_id"] != *id
                || prior["session_id"] != sid
                || prior["goal"]
                    .as_str()
                    .and_then(crate::project_dialogue::ProjectDialogue::read)
                    .is_none()
                || !pending_clarification(&prior).is_some_and(|n| {
                    n.is_initial_project() || n == ClarificationNeed::SourceQuestion
                })
            {
                return Err(Error::new(
                    409,
                    "source_clarification_stale",
                    "Initial project clarification belongs to another attempt",
                ));
            }
        }
    }
    store.enqueue_initial_message(
        conn,
        sid,
        record["id"].as_i64().ok_or_else(Error::missing)?,
        blocked,
        context.and_then(|c| c.clarification_of.as_deref()),
    )
}

pub(crate) fn accept_legacy_initial(
    store: &Store,
    conn: &Connection,
    sid: &str,
    record: &Value,
    blocked: bool,
) -> Result<()> {
    if let Some(accepted) = initial_message(store, conn, sid, record, None, blocked)? {
        let id = accepted["id"].as_str().ok_or_else(Error::missing)?;
        conn.execute("INSERT INTO conversation_source_inputs(message_id,context,outcome,attempt_id) VALUES (?1,'null',?2,?3)",
            params![record["id"].as_i64(), json!({"status":"accepted","attempt_id":id}).to_string(), id])?;
    }
    Ok(())
}

pub(crate) fn dispatched_attempt(store: &Store, record: &Value) -> Result<Option<String>> {
    let conn = store.connection()?;
    Ok(conn.query_row("SELECT s.attempt_id FROM conversation_source_inputs s JOIN conversation_messages m ON m.id=s.message_id WHERE m.id=?1 AND m.session_id=?2",
        params![record["id"].as_i64(), record["session_id"].as_str()], |row| row.get(0)).optional()?.flatten())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn admission_requires_explicit_modelling_or_bound_answer() {
        for text in [
            "你好",
            "谢谢",
            "这个孔怎么样",
            "1.9 mm",
            "今天有 12 mm 雨",
            "",
        ] {
            assert!(!modelling_request(text, false));
        }
        assert!(modelling_request("通孔半径改为", false));
        assert!(modelling_request("四个都改，通孔半径改为 1.9 mm", false));
        assert!(modelling_request("只改这个", false));
        assert!(modelling_request("只改这个孔，通孔半径改为 1.9 mm", false));
        assert!(modelling_request("请调整标注处", false));
        assert!(modelling_request("1.9 mm", true));
        assert!(!modelling_request("谢谢", true));
        assert!(!modelling_request("NaN mm", true));
    }
}
