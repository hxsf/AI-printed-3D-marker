//! Shared between the API and cad-agent. Only anonymous, ordered file contents
//! travel over project stdio. Both coordinators use the same progress receipts.
use super::marker::{
    operation_trace::{StageClock, ToolName, ToolStatus},
    source_edit::{Replacement, SourceObservation},
};
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

pub(super) const MAX_FRAME: usize = 4 * 1024 * 1024;

#[derive(Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(super) enum Operation {
    Create {
        text: String,
    },
    Replace {
        original: String,
        before: String,
        after: String,
    },
    ReplaceMany {
        original: String,
        changes: Vec<Replacement>,
    },
}

pub(super) fn encode<T: Serialize>(items: &[T]) -> Option<Vec<u8>> {
    let mut line = serde_json::to_vec(items).ok()?;
    line.push(b'\n');
    (line.len() <= MAX_FRAME).then_some(line)
}

pub(super) fn decode<T: DeserializeOwned>(bytes: &[u8]) -> Option<Vec<T>> {
    let body = bytes.strip_suffix(b"\n")?;
    if bytes.len() > MAX_FRAME || body.contains(&b'\n') {
        return None;
    }
    let items = serde_json::from_slice::<Vec<T>>(body).ok()?;
    (1..=12).contains(&items.len()).then_some(items)
}

pub(super) fn created(revision: i64, name: &str, text: &str, clock: &StageClock) -> Value {
    json!({
        "input_revision":revision, "stage":"source_tool", "message":format!("已创建 {name}。"),
        "source_tool":SourceObservation::CreateSourceFile {
            path:name.into(), sha256:format!("{:x}", Sha256::digest(text.as_bytes())), byte_length:text.len(),
        },
        "tool_timing":clock.tool(ToolName::CreateSourceFile, ToolStatus::Completed),
    })
}

pub(super) fn starting(revision: i64, root: bool) -> (Value, String) {
    let timing = StageClock::start().tool(ToolName::BuildSource, ToolStatus::Started);
    let message = if root {
        "已创建第一份项目源码，正在隔离环境生成 CAD。"
    } else {
        "已读取选定版本并应用源码变更，正在隔离环境重算 CAD。"
    };
    let event = json!({
        "input_revision":revision, "stage":"cad_build", "message":message, "tool_timing":timing,
    });
    (event, timing.call_id)
}
