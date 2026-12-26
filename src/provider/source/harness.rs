//! The project process runs the same tool loop as the standalone launcher.
//! Its only API is this turn's private pipe. There is no database, project
//! storage mount, arbitrary image/command selection or Docker access here.
use super::{
    CadWorker, INVALID, MAX_CALLS, Outcome, RESTART, Selection, SourceObservation, Store, Turn,
    Wire, Work, hash, measurement, progress, propose, store, transport, transport_message,
};
use crate::project_runtime::{Operation, Scope};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    io::{BufRead, Read, Write},
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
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
    Read {
        path: String,
        first_line: usize,
        last_line: usize,
    },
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
    pub measurements: std::sync::Mutex<Vec<Value>>,
    // Count permits at the API for both local and project planning.
    pub permits: AtomicUsize,
}

impl Host<'_> {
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
                    let limit = self.work.limit();
                    if self.permits.fetch_add(1, Ordering::Relaxed) >= limit {
                        return Err(INVALID);
                    }
                    return Ok(json!({"base":config.base,"key":config.key,"model":config.model}));
                }
                Request::Comment(text) => {
                    return record(
                        json!({"input_revision":rev,"stage":"model_comment","message":text}),
                    );
                }
                Request::InspectModel | Request::InspectPart(_) => {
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
                    return Ok(receipt);
                }
                Request::Inspect(pick) => {
                    let item = project()?.picks.get(*pick).ok_or(INVALID)?;
                    let message = match item.part.as_deref() {
                        Some(part) => format!("已读取标注 {pick} 的几何信息 · {part}"),
                        None => format!("已读取标注 {pick} 的参考信息，未绑定工件"),
                    };
                    return record(
                        json!({"input_revision":rev,"stage":"source_tool","tool":"inspect_pick",
                        "message":message}),
                    );
                }
                Request::Read {
                    path,
                    first_line,
                    last_line,
                } => {
                    let file = project()?.files.get(path).ok_or(INVALID)?;
                    if *first_line == 0
                        || last_line < first_line
                        || *last_line > file.lines().count()
                    {
                        return Err(INVALID);
                    }
                    progress(
                        &db,
                        self.row,
                        &format!(
                            "读取{} {path} 第 {first_line}–{last_line} 行",
                            if self.candidate.is_some() {
                                "本轮草稿"
                            } else {
                                "所选版本"
                            }
                        ),
                        SourceObservation::ReadSource {
                            path: path.clone(),
                            first_line: *first_line,
                            last_line: *last_line,
                            sha256: hash(file.as_bytes()),
                        },
                    )
                    .map_err(|_| RESTART)?;
                    return Ok(Value::Null);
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
                    && parts.iter().all(|p| project.picks.owners.contains(p)) =>
            {
                measurement::interference(self.store, self.row, project, cad, parts, scope).await
            }
            _ => Err(INVALID),
        }?;
        self.measurements.lock().unwrap().push(receipt.clone());
        Ok(receipt)
    }

    pub(super) async fn execute(
        &self,
        scope: Option<&Scope>,
    ) -> std::result::Result<Outcome, String> {
        let Some(scope) = scope else {
            return propose(&Worker::Local(self), self.work)
                .await
                .map_err(str::to_owned);
        };
        let stream = scope.connect(Operation::Plan).await.map_err(|_| BROKEN)?;
        let exchange = async {
            let mut io = BufReader::new(stream);
            let mut out = serde_json::to_vec(self.work).map_err(|_| INVALID)?;
            if out.len() >= 6 * 1024 * 1024 {
                return Err(INVALID.into());
            }
            out.push(b'\n');
            io.get_mut().write_all(&out).await.map_err(|_| BROKEN)?;
            let mut exchanges = 0;
            let mut buf = Vec::new();
            loop {
                buf.clear();
                (&mut io)
                    .take(MAX_FRAME + 1)
                    .read_until(b'\n', &mut buf)
                    .await
                    .map_err(|_| BROKEN)?;
                if buf.len() as u64 > MAX_FRAME || buf.last() != Some(&b'\n') {
                    return Err(BROKEN.into());
                }
                let frame: Frame = serde_json::from_slice(&buf).map_err(|_| BROKEN)?;
                match frame {
                    Frame::Live { phase, text, tool } => {
                        self.publish(&phase, &text, tool.as_deref())?
                    }
                    Frame::Request(req) => {
                        exchanges += 1;
                        if exchanges > MAX_CALLS * 3 {
                            return Err(INVALID.into());
                        }
                        let data = self.call(req, Some(scope)).await?;
                        let mut line = serde_json::to_vec(&data).map_err(|_| INVALID)?;
                        line.push(b'\n');
                        io.get_mut().write_all(&line).await.map_err(|_| BROKEN)?;
                    }
                    Frame::Done(result) => {
                        // No partial decision can create a revision.
                        if self.permits.load(Ordering::Relaxed) == 0
                            || !matches!(io.read_u8().await, Err(e) if e.kind()==std::io::ErrorKind::UnexpectedEof)
                        {
                            return Err(BROKEN.into());
                        }
                        return result;
                    }
                }
            }
        };
        tokio::time::timeout(Duration::from_secs(180), exchange)
            .await
            .map_err(|_| BROKEN)?
    }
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
