//! Local, read-only Issue prose from a verified frozen feedback package.
use crate::{
    feedback, feedback_archive, feedback_content,
    store::{Error, Result, Store},
};
use serde::Deserialize;
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};

pub(crate) const REQUEST_LIMIT: usize = 1024;
const OUTPUT_LIMIT: usize = 96 * 1024;

#[derive(Clone, Copy, Deserialize, PartialEq, Eq, PartialOrd, Ord)]
#[serde(rename_all = "snake_case")]
pub(crate) enum TextField {
    Expected,
    Actual,
    Description,
    Body,
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct DraftInput {
    #[serde(default)]
    include_text: Vec<TextField>,
    #[serde(default)]
    pub download: bool,
}

fn mismatch() -> Error {
    Error::new(
        409,
        "feedback_archive_mismatch",
        "Frozen feedback failed its integrity check",
    )
}

fn json_file(files: &BTreeMap<String, Vec<u8>>, name: &str) -> Result<Value> {
    serde_json::from_slice(files.get(name).ok_or_else(mismatch)?).map_err(|_| mismatch())
}

fn verified_files(
    store: &Store,
    sid: &str,
    id: &str,
) -> Result<(Value, BTreeMap<String, Vec<u8>>)> {
    // Both existing reads are scoped to the same immutable session/snapshot row.
    // Nothing is filled from live messages, events, previews, files or environment.
    let receipt = feedback::read(store, sid, id)?;
    if receipt["archive"]["byte_length"]
        .as_u64()
        .is_none_or(|length| length > (feedback_archive::MAX_BYTES + 64 * 1024) as u64)
    {
        return Err(mismatch());
    }
    let (archive, _) = feedback::download(store, sid, id)?;
    feedback_archive::verified_files(&receipt, &archive)
}

fn event_label(kind: Option<&str>) -> &'static str {
    match kind {
        Some("attempt_started") => "执行开始",
        Some("attempt_resumed") => "执行恢复",
        Some("attempt_corrected") => "要求纠正",
        Some("attempt_finished") => "执行结束",
        Some("checkpoint") => "检查点",
        Some("preview") => "预览归档",
        Some("progress") => "执行进度",
        Some("supplement") => "补充证据",
        Some("attempt_stop_requested") => "停止请求",
        Some("attempt_stop_cleanup") => "停止清理",
        _ => "未记录或不在公开字段清单内",
    }
}

fn stage_label(stage: Option<&str>) -> &'static str {
    match stage {
        Some("cad_build") => "CAD 构建",
        Some("source_tool") => "源码工具",
        Some("scripted_reply") => "离线回放回复",
        Some("scripted_tool") => "离线回放工具",
        _ => "未记录",
    }
}

fn state_label(state: Option<&str>) -> &'static str {
    match state {
        Some("running") => "进行中",
        Some("completed") => "已完成",
        Some("failed") => "失败",
        Some("awaiting_input") => "等待补答",
        Some("superseded") => "已被接替",
        _ => "未记录或不在公开字段清单内",
    }
}

fn slicer_version(process: &Value) -> Option<&str> {
    if process["schema"] != "feedback-slice-plate/v1" || process["slicer"]["name"] != "Bambu Studio"
    {
        return None;
    }
    let version = process["slicer"]["version"].as_str()?;
    let groups = version.split('.').collect::<Vec<_>>();
    (groups.len() == 4
        && groups.iter().all(|part| {
            !part.is_empty() && part.len() <= 3 && part.bytes().all(|byte| byte.is_ascii_digit())
        }))
    .then_some(version)
}

fn prose(files: &BTreeMap<String, Vec<u8>>, field: TextField) -> Result<String> {
    let value = if field == TextField::Body {
        if !files.contains_key("user-body.json") {
            return Err(Error::invalid(
                "Selected user text is absent from this frozen feedback",
            ));
        }
        let body = json_file(files, "user-body.json")?;
        if body["schema"] != "feedback-user-body/v1" {
            return Err(mismatch());
        }
        match body["body"]["format"].as_str() {
            Some("markdown") => body["body"]["text"]
                .as_str()
                .ok_or_else(mismatch)?
                .to_owned(),
            Some("rich_text") => {
                let blocks = body["body"]["blocks"]
                    .as_array()
                    .filter(|b| !b.is_empty() && b.len() <= 64)
                    .ok_or_else(mismatch)?;
                let mut texts = Vec::new();
                for block in blocks {
                    if !matches!(
                        block["type"].as_str(),
                        Some("paragraph" | "heading" | "quote" | "code" | "bullet")
                    ) {
                        return Err(mismatch());
                    }
                    texts.push(
                        block["text"]
                            .as_str()
                            .filter(|text| text.len() <= 4096)
                            .ok_or_else(mismatch)?,
                    );
                }
                texts.join("\n\n")
            }
            _ => return Err(mismatch()),
        }
    } else {
        let written = json_file(files, "feedback.json")?;
        let key = match field {
            TextField::Expected => "expected",
            TextField::Actual => "actual",
            TextField::Description => "description",
            TextField::Body => unreachable!(),
        };
        written[key]
            .as_str()
            .ok_or_else(|| {
                Error::invalid("Selected user text is absent from this frozen feedback")
            })?
            .to_owned()
    };
    let maximum = if field == TextField::Body {
        16 * 1024
    } else {
        8192
    };
    if value.len() > maximum {
        return Err(mismatch());
    }
    // Reuse the declared, deliberately non-exhaustive credential filter. This is
    // not an assertion that arbitrary user prose is suitable for public posting.
    Ok(feedback_content::clean_text(&value, maximum).0)
}

fn literal_block(text: &str) -> String {
    // Choose a fence longer than any run in the prose. HTML, image/link syntax
    // and user-supplied fences remain literal, never a Markdown resource embed.
    let longest = |ch| text.split(|c| c != ch).map(str::len).max().unwrap_or(0);
    let (character, length) = if longest('`') <= longest('~') {
        ('`', longest('`'))
    } else {
        ('~', longest('~'))
    };
    let fence = character.to_string().repeat((length + 1).max(3));
    format!("{fence}\n{text}\n{fence}\n")
}

fn render(
    manifest: &Value,
    files: &BTreeMap<String, Vec<u8>>,
    fields: &[TextField],
) -> Result<String> {
    let selection = &manifest["selection"];
    let events = json_file(files, "events.json")?;
    if events["session_id"] != manifest["scope"]["session_id"] {
        return Err(mismatch());
    }
    let rows = events["events"].as_array().ok_or_else(mismatch)?;
    let matching = rows
        .iter()
        .filter(|row| row["id"] == selection["event_id"])
        .collect::<Vec<_>>();
    if matching.len() > 1
        || matching
            .first()
            .is_some_and(|row| row["attempt_id"] != selection["attempt_id"])
    {
        return Err(mismatch());
    }
    let event = matching.first().copied().unwrap_or(&Value::Null);
    let kind = if event["kind"] == selection["event_kind"] {
        event["kind"].as_str()
    } else {
        None
    };
    let stage = if kind.is_some() {
        event["stage"].as_str()
    } else {
        None
    };
    let process = json_file(files, "process.json")?;
    if process["schema"] == "feedback-slice-plate/v1"
        && (process["session_id"] != manifest["scope"]["session_id"]
            || process["preview_id"] != selection["preview_id"]
            || process["slice_id"] != selection["slice_id"]
            || process["plate_number"] != selection["plate_number"])
    {
        return Err(mismatch());
    }
    let mut out = format!(
        "# 工作台反馈 · Issue 正文草稿\n\n仅供本机预览；尚未批准或发送。成功但结果不符也可反馈。\n\n## 固定诊断字段\n\n- 选中事件：{}\n- 该事件记录的阶段：{}\n- 捕获时执行状态：{}\n- 错误类别：未记录，不能据此判断是否发生错误\n- 应用软件版本：未记录\n",
        event_label(kind),
        stage_label(stage),
        state_label(selection["attempt_state"].as_str())
    );
    if let Some(version) = slicer_version(&process) {
        out.push_str(&format!("- 切片器：Bambu Studio {version}（冻结记录）\n"));
    } else {
        out.push_str("- 切片器版本：未记录或不在公开字段清单内\n");
    }
    out.push_str("\n诊断字段可能不完整；不从当前环境或自由文本推测故障原因。\n\n## 本次明确选入的用户文字\n\n");
    if fields.is_empty() {
        out.push_str("未选入用户文字。\n");
    }
    for field in fields {
        let title = match field {
            TextField::Expected => "期望",
            TextField::Actual => "实际",
            TextField::Description => "描述",
            TextField::Body => "补充正文",
        };
        out.push_str(&format!(
            "\n### {title}\n\n{}",
            literal_block(&prose(files, *field)?)
        ));
    }
    out.push_str("\n未自动附带对话、操作明细、标识、文件路径、模型、图片、日志、素材摘要或附件地址。选入文字只做有限凭据模式过滤，请自行核对公开范围；本草稿不附私有诊断包。\n");
    if out.len() > OUTPUT_LIMIT {
        return Err(Error::invalid("Issue draft exceeds the text output limit"));
    }
    Ok(out)
}

pub(crate) fn preview(store: &Store, sid: &str, id: &str, input: DraftInput) -> Result<Vec<u8>> {
    let fields = input.include_text.iter().copied().collect::<BTreeSet<_>>();
    if input.include_text.len() > 4 || fields.len() != input.include_text.len() {
        return Err(Error::invalid("Select each user text field at most once"));
    }
    let (manifest, files) = verified_files(store, sid, id)?;
    // Canonical ordering makes repeated previews deterministic, not a saved draft.
    Ok(render(&manifest, &files, &fields.into_iter().collect::<Vec<_>>())?.into_bytes())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn issue_draft_fences_untrusted_prose_and_restricts_versions() {
        let text = "```\n<img src='https://private.invalid/pixel'>\n![x](https://private.invalid/img)\n~~~";
        let block = literal_block(text);
        assert!(block.starts_with("````\n") && block.ends_with("\n````\n"));
        let mut process = json!({"schema":"feedback-slice-plate/v1","slicer":{"name":"Bambu Studio","version":"02.09.02.62"}});
        assert_eq!(slicer_version(&process), Some("02.09.02.62"));
        for value in [
            "02.09.02.62 /private/file",
            "deadbeef",
            "02.09.02",
            "2.9999.2.62",
            "[2](https://invalid.test)",
        ] {
            process["slicer"]["version"] = json!(value);
            assert!(slicer_version(&process).is_none());
        }
        process["slicer"] = json!({"name":"private-name","version":"02.09.02.62"});
        assert!(slicer_version(&process).is_none());
    }

    #[test]
    fn issue_draft_default_never_projects_free_text_or_identifiers() {
        let manifest = json!({"scope":{"session_id":"PRIVATE-SID"},"selection":{"event_id":1,"event_kind":"progress","attempt_id":"PRIVATE-AID","attempt_state":"completed"}});
        let files = BTreeMap::from([
            ("events.json".into(), serde_json::to_vec(&json!({"session_id":"PRIVATE-SID","events":[{"id":1,"attempt_id":"PRIVATE-AID","kind":"progress","stage":"cad_build","message":"PRIVATE-MESSAGE","outcome":"PRIVATE-ERROR","source_tool":{"path":"PRIVATE-PATH"}}]})).unwrap()),
            ("process.json".into(), serde_json::to_vec(&json!({"warning":"PRIVATE-LOG","sha256":"PRIVATE-HASH"})).unwrap()),
            ("feedback.json".into(), serde_json::to_vec(&json!({"expected":"PRIVATE-EXPECTED","actual":"PRIVATE-ACTUAL"})).unwrap()),
        ]);
        let out = render(&manifest, &files, &[]).unwrap();
        assert!(!out.contains("PRIVATE"));
        assert!(out.contains("CAD 构建") && out.contains("已完成"));
        let selected = render(&manifest, &files, &[TextField::Expected]).unwrap();
        assert!(selected.contains("PRIVATE-EXPECTED") && !selected.contains("PRIVATE-ACTUAL"));
        assert!(render(&manifest, &files, &[TextField::Description]).is_err());
    }
}
