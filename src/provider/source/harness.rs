//! The project process runs the same tool loop as the standalone launcher.
//! Its only API is this turn's private pipe. There is no database, project
//! storage mount, arbitrary image/command selection or Docker access here.
use super::{
    CadWorker, INVALID, Outcome, RECENT_MEASUREMENTS, RESTART, Selection, SourceObservation, Store,
    Turn, Wire, Work, hash, measurement, progress, propose, store, transport, transport_message,
    windows,
};
use crate::project_runtime::{Operation, Scope};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    io::{BufRead, Read, Write},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::Duration,
};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};

const BROKEN: &str = "项目 Worker 连接中断，本轮未自动重发。请检查项目调度器。";
const MAX_FRAME: u64 = 4 * 1024 * 1024;
type Reply<T> = std::result::Result<T, &'static str>;

#[derive(Serialize, Deserialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub(super) enum Request {
    // Permit each outbound call against the still-live settings and revision.
    Permit,
    Comment(String),
    InspectModel,
    InspectPart(usize),
    Inspect(usize),
    Read(windows::Read),
    Gap([usize; 2]),
    Interference([String; 2]),
}

#[derive(Serialize, Deserialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
enum Frame {
    Request(Request),
    Live {
        phase: String,
        text: String,
        tool: Option<String>,
    },
    Done(std::result::Result<Outcome, String>),
}

pub(super) struct Host<'a> {
    pub store: &'a Arc<Store>,
    pub row: &'a Value,
    pub selected: &'a Selection,
    pub live: &'a Turn,
    pub cad: Option<&'a CadWorker>,
    pub work: &'a Work,
    pub candidate: Option<&'a super::review::Candidate>,
    // Keep the exact receipts returned by this host, not model paraphrases.
    pub reads: std::sync::Mutex<Value>,
    pub inspections: std::sync::Mutex<Value>,
    pub measurements: std::sync::Mutex<Vec<Value>>,
    // A project worker cannot submit a decision without authorization.
    pub permitted: AtomicBool,
}

impl Host<'_> {
    // Carry only geometry that the model actually inspected or resumed.
    // Source windows and patch permissions never cross a build.
    pub(super) fn observations(&self) -> Value {
        let mut seen = self.inspections.lock().unwrap().take();
        if let Some(summary) = self.work.input.get("model") {
            seen["model"] = summary.clone();
        }
        for key in ["parts", "geometry"] {
            if let Some(previous) = self.work.input[key].as_object() {
                for (number, value) in previous {
                    seen[key][number] = value.clone();
                }
            }
        }
        seen
    }

    fn publish(&self, phase: &str, text: &str, tool: Option<&str>) -> Reply<()> {
        if self
            .selected
            .config
            .lock()
            .unwrap()
            .as_ref()
            .is_none_or(|c| c.version != self.selected.version)
        {
            return Err(RESTART);
        }
        self.live.publish(phase, text, tool);
        Ok(())
    }

    async fn call(&self, req: Request, scope: Option<&Scope>) -> Reply<Value> {
        let id = self.row["id"].as_str().ok_or(RESTART)?;
        let rev = self.row["input_revision"].as_i64().ok_or(RESTART)?;
        let sid = self.row["session_id"].as_str().ok_or(RESTART)?;
        let project = || self.work.project.as_ref().ok_or(RESTART);
        {
            let db = self.store.connection().map_err(|_| RESTART)?;
            let frozen = store::fence(&db, id, rev, true).map_err(|_| RESTART)?;
            if frozen["session_id"] != sid
                || frozen["base_preview_id"] != self.row["base_preview_id"]
                || frozen["goal"] != self.row["goal"]
                || frozen["checkpoint"] != self.row["checkpoint"]
            {
                return Err(RESTART);
            }
            let selected = self.selected.config.lock().unwrap();
            let config = selected
                .as_ref()
                .filter(|c| c.version == self.selected.version)
                .ok_or(RESTART)?;
            let record = |event| {
                store::event(&db, sid, id, None, "progress", event)
                    .map(|_| Value::Null)
                    .map_err(|_| RESTART)
            };
            match &req {
                Request::Permit => {
                    self.permitted.store(true, Ordering::Relaxed);
                    return Ok(json!({"base":config.base,"key":config.key,"model":config.model}));
                }
                Request::Comment(text) => {
                    return record(
                        json!({"input_revision":rev,"stage":"model_comment","message":text}),
                    );
                }
                Request::InspectModel | Request::InspectPart(_) => {
                    if matches!(self.work.task, super::Task::Repair { .. }) {
                        return Err(INVALID);
                    }
                    let archived = project()?;
                    let (receipt, message) = if let Request::InspectPart(number) = &req {
                        (
                            archived
                                .picks
                                .inspect_part(archived.revision, *number)
                                .ok_or(INVALID)?,
                            format!("已读取修订 {} 的工件 {number} 几何", archived.revision),
                        )
                    } else {
                        (
                            archived.picks.inspect_model(archived.revision),
                            format!("已读取修订 {} 的整体尺寸和工件清单", archived.revision),
                        )
                    };
                    record(json!({"input_revision":rev,"stage":"source_tool",
                        "tool":receipt["tool"],"message":message}))?;
                    let mut seen = self.inspections.lock().unwrap();
                    if let Request::InspectPart(number) = &req {
                        seen["parts"][number.to_string()] = receipt.clone();
                    } else {
                        seen["model"] = receipt.clone();
                    }
                    return Ok(receipt);
                }
                Request::Inspect(pick) => {
                    let item = project()?.picks.get(*pick).ok_or(INVALID)?;
                    let message = match item.part.as_deref() {
                        Some(part) => format!("已读取标注 {pick} 的几何信息 · {part}"),
                        None => format!("已读取标注 {pick} 的参考信息，未绑定工件"),
                    };
                    record(
                        json!({"input_revision":rev,"stage":"source_tool","tool":"inspect_pick",
                        "message":message}),
                    )?;
                    let receipt = json!({"tool":"inspect_pick","ok":true,"data":item.detail});
                    self.inspections.lock().unwrap()["geometry"][pick.to_string()] =
                        receipt.clone();
                    return Ok(receipt);
                }
                Request::Read(request) => {
                    let project = project()?;
                    let read = request.select(project);
                    if read["ok"] == false {
                        return Ok(read);
                    }
                    let path = read["path"].as_str().ok_or(INVALID)?;
                    let file = project.files.get(path).ok_or(INVALID)?;
                    let first_line = read["first_line"].as_u64().ok_or(INVALID)? as usize;
                    let last_line = read["last_line"].as_u64().ok_or(INVALID)? as usize;
                    progress(
                        &db,
                        self.row,
                        &format!(
                            "读取{} {path} 第 {first_line}–{last_line} 行",
                            if matches!(self.work.task, super::Task::Repair { .. }) {
                                "失败草稿"
                            } else if self.candidate.is_some() {
                                "本轮草稿"
                            } else {
                                "所选版本"
                            }
                        ),
                        SourceObservation::ReadSource {
                            path: path.into(),
                            first_line,
                            last_line,
                            sha256: hash(file.as_bytes()),
                        },
                    )
                    .map_err(|_| RESTART)?;
                    windows::remember(&mut self.reads.lock().unwrap(), read.clone());
                    return Ok(read);
                }
                _ => {}
            }
        }
        // Exact queries are scoped to the frozen parent or to this draft.
        let cad = self.cad.ok_or(RESTART)?;
        let project = project()?;
        let receipt = match req {
            Request::Gap(pair)
                if pair[0] != pair[1]
                    && pair
                        .iter()
                        .all(|n| measurement::eligible_elements(&project.picks).contains(n)) =>
            {
                measurement::gap(self.store, self.row, project, cad, pair, scope).await
            }
            Request::Interference(parts) if self.candidate.is_some() => {
                self.candidate
                    .ok_or(RESTART)?
                    .measure(self.store, self.row, project, cad, parts, scope)
                    .await
            }
            Request::Interference(parts)
                if parts[0] != parts[1]
                    && parts.iter().all(|p| project.picks.part_names().contains(p)) =>
            {
                measurement::interference(self.store, self.row, project, cad, parts, scope).await
            }
            _ => Err(INVALID),
        }?;
        if receipt["ok"] == false {
            return Ok(receipt);
        }
        let mut recent = self.measurements.lock().unwrap();
        if recent.len() == RECENT_MEASUREMENTS {
            recent.remove(0);
        }
        recent.push(receipt.clone());
        Ok(receipt)
    }

    pub(super) async fn execute(
        &self,
        scope: Option<&Scope>,
    ) -> std::result::Result<Outcome, String> {
        *self.reads.lock().unwrap() = windows::seed(&self.work.input);
        let mut outcome = self.execute_plan(scope).await?;
        let reads = self.reads.lock().unwrap();
        match &mut outcome {
            Outcome::Ask(_, resume) => {
                if let Some(proposed) = resume.get("edit_scope") {
                    let project = self.work.project.as_ref().ok_or(INVALID)?;
                    if self.work.input["_scope"] != true || project.native_parameters.is_none() {
                        return Err(INVALID.into());
                    }
                    project
                        .picks
                        .approve(serde_json::from_value(proposed.clone()).map_err(|_| INVALID)?)
                        .map_err(|_| INVALID)?;
                }
                windows::save(&reads, resume)?;
            }
            Outcome::Build {
                edit, target_pick, ..
            } => {
                if self.work.input.get("edit_blocked").is_some()
                    || (self.work.input.get("approved_scope").is_some() && target_pick.is_some())
                {
                    return Err(INVALID.into());
                }
                let project = self.work.project.as_ref().ok_or(INVALID)?;
                if !windows::permits(&reads, project, edit) {
                    return Err(INVALID.into());
                }
            }
            _ => {}
        }
        Ok(outcome)
    }

    async fn execute_plan(&self, scope: Option<&Scope>) -> std::result::Result<Outcome, String> {
        let Some(scope) = scope else {
            return propose(&Worker::Local(self), self.work)
                .await
                .map_err(str::to_owned);
        };
        let stream = scope.connect(Operation::Plan).await.map_err(|_| BROKEN)?;
        let mut io = BufReader::new(stream);
        let mut out = serde_json::to_vec(self.work).map_err(|_| INVALID)?;
        if out.len() >= 6 * 1024 * 1024 {
            return Err(INVALID.into());
        }
        out.push(b'\n');
        plan_io(io.get_mut().write_all(&out)).await?;
        let mut buf = Vec::new();
        loop {
            buf.clear();
            plan_io((&mut io).take(MAX_FRAME + 1).read_until(b'\n', &mut buf)).await?;
            if buf.len() as u64 > MAX_FRAME || buf.last() != Some(&b'\n') {
                return Err(BROKEN.into());
            }
            let frame: Frame = serde_json::from_slice(&buf).map_err(|_| BROKEN)?;
            match frame {
                Frame::Live { phase, text, tool } => {
                    self.publish(&phase, &text, tool.as_deref())?
                }
                Frame::Request(req) => {
                    let data = self.call(req, Some(scope)).await?;
                    let mut line = serde_json::to_vec(&data).map_err(|_| INVALID)?;
                    line.push(b'\n');
                    plan_io(io.get_mut().write_all(&line)).await?;
                }
                Frame::Done(result) => {
                    // No partial decision can create a revision.
                    if !self.permitted.load(Ordering::Relaxed)
                        || plan_io(io.read(&mut [0; 1])).await? != 0
                    {
                        return Err(BROKEN.into());
                    }
                    return result;
                }
            }
        }
    }
}

// Bound a stuck pipe, never the duration or number of steps of a live turn.
async fn plan_io<T>(op: impl Future<Output = std::io::Result<T>>) -> Reply<T> {
    tokio::time::timeout(Duration::from_secs(180), op)
        .await
        .map_err(|_| BROKEN)?
        .map_err(|_| BROKEN)
}

pub(super) enum Worker<'a> {
    Local(&'a Host<'a>),
    Project,
}

fn send(frame: Frame) -> Reply<()> {
    let mut stdout = std::io::stdout().lock();
    serde_json::to_writer(&mut stdout, &frame).map_err(|_| BROKEN)?;
    stdout
        .write_all(b"\n")
        .and_then(|_| stdout.flush())
        .map_err(|_| BROKEN)
}
fn read<T: serde::de::DeserializeOwned>(limit: u64) -> Reply<T> {
    let mut line = Vec::new();
    std::io::stdin()
        .lock()
        .take(limit + 1)
        .read_until(b'\n', &mut line)
        .map_err(|_| BROKEN)?;
    if line.last() != Some(&b'\n') || line.len() as u64 > limit {
        return Err(BROKEN);
    }
    serde_json::from_slice(&line).map_err(|_| BROKEN)
}

impl Worker<'_> {
    pub(super) fn publish(&self, phase: &str, text: &str, tool: Option<&str>) -> Reply<()> {
        match self {
            Self::Local(host) => host.publish(phase, text, tool),
            Self::Project => send(Frame::Live {
                phase: phase.to_owned(),
                text: text.to_owned(),
                tool: tool.map(str::to_owned),
            }),
        }
    }
    pub(super) async fn call(&self, req: Request) -> Reply<Value> {
        match self {
            Self::Local(host) => host.call(req, None).await,
            Self::Project => {
                send(Frame::Request(req))?;
                read(MAX_FRAME)
            }
        }
    }
    pub(super) async fn request(&self, input: &Value, root: bool, freecad: bool) -> Reply<Wire> {
        let mut payload = self.call(Request::Permit).await?;
        payload["managed_root"] = json!(root);
        payload["freecad"] = json!(freecad);
        payload["input"] = input.clone();
        let bytes = serde_json::to_vec(&payload).map_err(|_| INVALID)?;
        let output = transport(bytes, |phase, text, tool| self.publish(phase, text, tool))
            .await
            .map_err(transport_message)?;
        let wire = serde_json::from_slice(&output.raw).map_err(|_| INVALID)?;
        if let Some(text) = output.comment.filter(|t| !t.trim().is_empty()) {
            self.call(Request::Comment(text)).await?;
        }
        Ok(wire)
    }
}

// Invoked once per conversation turn, inside the project's trusted Worker.
// The untrusted Python runner has neither this pipe nor its environment.
pub async fn worker_main() -> Reply<()> {
    let work: Work = read(6 * 1024 * 1024)?;
    let result = propose(&Worker::Project, &work)
        .await
        .map_err(str::to_owned);
    send(Frame::Done(result))
}
