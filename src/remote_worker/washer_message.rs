//! Bounded ordinary messages for the single installed washer recipe.
use super::{diff_base, pending};
use crate::{
    contract::{
        ClarificationNeed, EventInput, ParameterEdit, ProgressStage, StartAttempt,
        StartParameterEdit,
    },
    source_edit::SourceGoal,
    source_parameters::Profile,
    source_project::ProjectGoal,
    store::{Error, Result, Store, session},
};
use rusqlite::Connection;
use serde_json::Value;

pub(crate) enum WasherRequest<'a> {
    Offline(&'a std::path::Path, &'a str),
    Diameter(&'a str),
    Side(f64),
    Answer(&'a str),
    Ask,
    Restate,
}

impl<'a> WasherRequest<'a> {
    // Local prompts also accept unfinished numbers (including an empty
    // value before "mm"). Only a complete named command can switch away
    // from a pending parameter question. The recipe still checks the range.
    pub(crate) fn is_named_command(&self) -> bool {
        let Self::Diameter(value) = self else {
            return matches!(self, Self::Side(_));
        };
        let digits = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit());
        match value.split_once('.') {
            Some((whole, fraction)) => digits(whole) && digits(fraction),
            None => digits(value),
        }
    }

    // Only the one declared diameter. Never scan prose for a plausible number,
    // infer a radius, or turn an arbitrary scalar into an unbound edit.
    pub(crate) fn from_diameter_text(text: &'a str, answering: bool, tagged: bool) -> Option<Self> {
        let text = sentence(text);
        let command = text.strip_prefix(['把', '将']).unwrap_or(text);
        let named = ["孔径", "中心孔径", "中心孔直径", "中心通孔直径", "通孔直径"]
            .into_iter()
            .find_map(|name| command.strip_prefix(name))
            .or_else(|| command.strip_prefix("只改这个孔，直径").filter(|_| tagged));
        let mm = |s: &'a str| {
            s.strip_suffix("mm")
                .or_else(|| s.strip_suffix("毫米"))
                .map(str::trim)
        };
        let numeric = |s: &str| s.bytes().all(|b| b.is_ascii_digit() || b == b'.');
        if let Some(rest) = named {
            let rest = rest.trim_start();
            let value = rest
                .strip_prefix("改为")
                .or_else(|| rest.strip_prefix("改成"));
            if let Some(value) = value.map(str::trim) {
                return Some(match mm(value) {
                    Some(number) if numeric(number) => Self::Diameter(number),
                    None if numeric(value) => Self::Ask,
                    _ => Self::Restate,
                });
            }
            return matches!(
                rest,
                "改大一点" | "改小一点" | "改一下" | "再大一点" | "再小一点"
            )
            .then_some(Self::Ask);
        }
        if command.starts_with("只改这个孔，") {
            return Some(Self::Restate);
        }
        if matches!(
            command,
            "孔改大一点" | "孔改小一点" | "孔改一下" | "请把孔改一下" | "只改这个孔"
        ) {
            return Some(Self::Ask);
        }
        if answering && text.starts_with(|c: char| c.is_ascii_digit()) {
            return match mm(text) {
                Some(value) if numeric(value) => Some(Self::Answer(value)),
                Some(_) => Some(Self::Restate),
                None => numeric(text).then_some(Self::Restate),
            };
        }
        None
    }
}

fn sentence(text: &str) -> &str {
    let text = text.trim();
    text.strip_suffix(['。', '.']).unwrap_or(text).trim_end()
}

fn invalid_target() -> Error {
    Error::reference("请明确选择同一归档方垫片及其唯一的中心通孔。")
}

// The parameter panel, local commands and online planner all use the
// same installed-recipe and archive checks. A generic Python profile is insufficient.
pub(crate) fn washer_base(
    store: &Store,
    conn: &Connection,
    base: &str,
    source: Option<&SourceGoal>,
) -> Result<Option<(ProjectGoal, Profile)>> {
    let Some((commit, tree)) = crate::source_git::verified_tree(store.root(), conn, base)? else {
        return Ok(None);
    };
    if source.is_some_and(|source| source.source_commit_id != commit) {
        return Err(invalid_target());
    }
    let Some(project) = ProjectGoal::frozen_washer(&tree.files) else {
        return Ok(None);
    };
    let profile = Profile::from_verified(commit, &tree.files).ok_or_else(invalid_target)?;
    let model: String = conn.query_row(
        "SELECT s.model_uid FROM sessions s JOIN previews p ON s.id=p.session_id WHERE p.id=?1",
        [base],
        |row| row.get(0),
    )?;
    let parent = diff_base(conn, base)?;
    if parent.identity["part_id"] != "square-washer"
        || parent.identity["version"] != "v1"
        || parent.identity["model_uid"] != model
        || parent.brep_base64.len() > 512 * 1024
    {
        return Err(invalid_target());
    }
    let index: Vec<u8> = conn.query_row(
        "SELECT content FROM snapshot_artifacts WHERE preview_id=?1 AND name='geometry-index.json'",
        [base],
        |r| r.get(0),
    )?;
    let index: Value = serde_json::from_slice(&index)?;
    let mut walls = index["faces"]
        .as_array()
        .ok_or_else(invalid_target)?
        .iter()
        .filter(|f| f["description"]["geometry_type"] == "CYLINDER");
    let wall = walls.next().ok_or_else(invalid_target)?;
    if walls.count() != project.through_holes_mm.len() {
        return Err(invalid_target());
    }
    let attachments = source
        .and_then(|goal| goal.message.as_ref())
        .map_or(&[][..], |message| message.attachments.as_slice());
    match attachments {
        [] => (),
        // Multiple cylindrical walls cannot authorize the old single-wall shortcut.
        [picked] if project.through_holes_mm.is_empty() => {
            let reference = &picked.attachment["source"]["annotation"]["reference"];
            if picked.attachment["preview_id"] != base
                || picked.source_commit_id.as_ref() != source.map(|s| &s.source_commit_id)
                || picked.cad_identity.as_ref() != Some(&parent.identity)
                || reference["kind"] != "face"
                || reference["preview_id"] != base
                || reference["entity_id"]
                    != format!(
                        "square-washer/{}",
                        wall["element_id"].as_str().ok_or_else(invalid_target)?
                    )
            {
                return Err(invalid_target());
            }
        }
        _ => return Err(invalid_target()),
    }
    Ok(Some((project, profile)))
}

fn ask(
    store: &Store,
    conn: &Connection,
    sid: &str,
    input: StartAttempt,
    need: ClarificationNeed,
) -> Result<String> {
    let row = store.start_attempt_in(conn, sid, input, true)?;
    let id = row["id"].as_str().ok_or_else(Error::missing)?;
    store.append_event_in(
        conn,
        id,
        EventInput {
            input_revision: row["input_revision"].as_i64().ok_or_else(Error::missing)?,
            stage: Some(ProgressStage::ScriptedReply),
            message: need.question().into(),
            clarification: Some(need),
            preview_id: None,
            source_tool: None,
            tool_timing: None,
        },
    )?;
    Ok(id.into())
}

pub(crate) fn accept_washer(
    store: &Store,
    conn: &Connection,
    sid: &str,
    input: StartAttempt,
    source: SourceGoal,
    (project, profile): (ProjectGoal, Profile),
    request: WasherRequest<'_>,
) -> Result<String> {
    let base = input
        .base_preview_id
        .as_deref()
        .ok_or_else(invalid_target)?;
    let revision = input.expected_input_revision;
    let current = session(conn, sid)?;
    if current["input_revision"] != revision {
        return Err(Error::new(
            409,
            "revision_conflict",
            "会话版本已更新，请重新选择基准。",
        ));
    }
    if current["state"] != "idle" || pending(conn, sid)? {
        return Err(Error::new(409, "agent_busy", "请等待当前任务结束。"));
    }
    let message = source.message.as_ref().ok_or_else(invalid_target)?;
    let clarify = |input, need| ask(store, conn, sid, input, need);
    let decision = match request {
        WasherRequest::Offline(executable, mm) => {
            // The original opt-in annotated program is still current-version only.
            if current["current_preview_id"] != base || message.attachments.len() != 1 {
                return Err(invalid_target());
            }
            let Some(expected) = project.hole_edit(mm) else {
                return clarify(input, ClarificationNeed::SourceWasherDiameter);
            };
            let decision = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .map_err(|_| Error::internal("Decision runtime unavailable"))?
                .block_on(crate::project_dialogue::decide_typed::<ParameterEdit>(
                    executable,
                    &serde_json::to_vec(&source)?,
                ))
                .map_err(|_| Error::invalid("No valid offline parameter decision"))?;
            if decision != expected {
                return Err(Error::invalid(
                    "Offline decision differs from the requested diameter",
                ));
            }
            Some(decision)
        }
        WasherRequest::Side(value) => Some(ParameterEdit {
            parameter_id: "side_mm".into(),
            value,
        }),
        WasherRequest::Diameter(mm) => project.hole_edit(mm),
        WasherRequest::Answer(mm) => {
            let prior = message.clarification.as_ref().ok_or_else(invalid_target)?;
            let Some(edit) = project.hole_edit(mm) else {
                return clarify(input, ClarificationNeed::SourceWasherCommand);
            };
            let text = sentence(&prior.text);
            // A bare number cannot choose a parameter in a compound request
            // or reverse a requested increase/decrease without confirmation.
            if !matches!(
                prior.need,
                ClarificationNeed::SourceWasherDiameter | ClarificationNeed::SourceUnchanged
            ) || (text.ends_with("大一点") && edit.value <= project.hole_diameter())
                || (text.ends_with("小一点") && edit.value >= project.hole_diameter())
            {
                return clarify(input, ClarificationNeed::SourceWasherCommand);
            }
            Some(edit)
        }
        WasherRequest::Restate => {
            return clarify(input, ClarificationNeed::SourceWasherCommand);
        }
        WasherRequest::Ask => None,
    };
    let Some(decision) = decision else {
        return clarify(input, ClarificationNeed::SourceWasherDiameter);
    };
    let side = decision.parameter_id == "side_mm";
    let input = match store.parameter_edit_goal_in(
        conn,
        sid,
        StartParameterEdit {
            base_preview_id: base.into(),
            expected_input_revision: revision,
            parameter: decision,
        },
    ) {
        // Never open a diameter question after a failed side assignment.
        Err(error) if side && error.code == "parameter_unchanged" => {
            return Err(Error::new(
                422,
                error.code,
                "所选版本已是该边长。请输入不同的目标值。",
            ));
        }
        Err(error) if side && error.code == "invalid_parameter" => {
            let message = match profile.entries().iter().find(|p| p["id"] == "side_mm") {
                Some(p) => format!(
                    "所选版本的边长范围为 {} 至 {} mm，步进为 {} mm。",
                    p["minimum"], p["maximum"], p["step"]
                ),
                None => "所选版本未开放边长修改。请在「参数」中查看该版可改的尺寸。".into(),
            };
            return Err(Error::new(422, error.code, message));
        }
        Err(error) if error.code == "parameter_unchanged" => {
            return clarify(input, ClarificationNeed::SourceUnchanged);
        }
        result => result?,
    };
    project.patched_parameter(&SourceGoal::read(&input.goal).ok_or_else(invalid_target)?)?;
    let row = store.start_attempt_in(conn, sid, input, true)?;
    let id = row["id"].as_str().ok_or_else(Error::missing)?;
    conn.execute(
        "INSERT INTO remote_worker_jobs(attempt_id,kind) VALUES (?1,'washer_hole')",
        [id],
    )?;
    Ok(id.into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn named_diameter_must_be_a_single_absolute_value_with_units() {
        let project = ProjectGoal::read(
            r#"{"command":"create_cad_source_project","side_mm":40.5,"hole_diameter_mm":8,"thickness_mm":4}"#,
        ).unwrap();
        let edit = |text, tagged| match WasherRequest::from_diameter_text(text, false, tagged) {
            Some(WasherRequest::Diameter(mm)) => project.hole_edit(mm).map(|edit| edit.value),
            _ => None,
        };
        assert_eq!(edit("把孔径改为 8.8 mm", false), Some(8.8));
        assert_eq!(edit("将中心通孔直径改成 36.50 毫米。", false), Some(36.5));
        assert_eq!(edit("只改这个孔，直径改为 2 mm", true), Some(2.0));
        for text in [
            "把孔径改大一点",
            "只改这个孔，直径改为 2 mm",
            "孔径改为 8",
            "孔径改为 +8 mm",
            "孔径改为 8.001 mm",
            "孔径改为 8e0 mm",
            "孔径改为 1.99 mm",
            "孔径改为 36.51 mm",
            "孔径改为 9 mm，厚度改为 4 mm",
            "孔径改为 8 或 9 mm",
            "孔径改为 8 mm 后运行 model.py",
            "不要把孔径改为 9 mm",
            "通孔半径改为 3 mm",
            "8.5 mm",
            "谢谢",
        ] {
            assert_eq!(edit(text, false), None, "{text}");
        }
    }

    #[test]
    fn diameter_commands_must_be_complete_to_replace_a_parameter_question() {
        let command = |text| {
            WasherRequest::from_diameter_text(text, true, false)
                .is_some_and(|h| h.is_named_command())
        };
        assert!(command("把孔径改为 8.8 mm"));
        assert!(command("将中心通孔直径改成 9 毫米。"));
        for text in [
            "8.8 mm",
            "8.8",
            "把厚度改为 8.8 mm",
            "孔径改为 8.8",
            "孔径改为 mm",
            "孔径改为 8..8 mm",
            "把孔径改大一点",
            "孔径改为 8.8 mm，厚度改为 5 mm",
        ] {
            assert!(!command(text), "{text}");
        }
    }

    #[test]
    fn only_bound_answers_can_supply_a_scalar() {
        assert!(matches!(
            WasherRequest::from_diameter_text("孔径改为", false, false),
            Some(WasherRequest::Ask)
        ));
        assert!(matches!(
            WasherRequest::from_diameter_text("把孔改大一点", false, false),
            Some(WasherRequest::Ask)
        ));
        assert!(matches!(
            WasherRequest::from_diameter_text("8.5 mm", true, false),
            Some(WasherRequest::Answer("8.5"))
        ));
        assert!(WasherRequest::from_diameter_text("8.5 mm", false, false).is_none());
        assert!(matches!(
            WasherRequest::from_diameter_text("8.5", true, false),
            Some(WasherRequest::Restate)
        ));
        assert!(WasherRequest::from_diameter_text("谢谢", true, false).is_none());
        assert!(WasherRequest::from_diameter_text("孔径改完了吗", true, false).is_none());
        for text in [
            "孔径改为 8 mm，厚度改为 3 mm",
            "孔径改为 8 或 9 mm",
            "8 mm，厚度 3 mm",
        ] {
            assert!(matches!(
                WasherRequest::from_diameter_text(text, true, false),
                Some(WasherRequest::Restate)
            ));
        }
    }
}
