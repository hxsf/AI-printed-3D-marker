//! Explicit single-owner, process-local Responses configuration.
use crate::{
    message_source::{InitialOrigin, apply_initial},
    snapshot::hash,
    store::{self, Error, Result, Store},
};
use axum::{Extension, Json, body::Bytes, http::HeaderMap};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    collections::VecDeque,
    os::unix::fs::PermissionsExt,
    process::Stdio,
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::io::AsyncWriteExt;
mod creation;
pub(crate) mod live;
use creation::Choice;
use initial::InitialPlan;
pub(crate) mod initial;
mod parameter;
#[cfg(feature = "pcb-inspect")]
pub(crate) mod selected;
pub(crate) mod source;
pub(crate) use parameter::{interrupted_edits, local_side_target, proposal};

#[derive(Clone)]
pub(crate) struct Provider {
    access: Option<String>,
    config: Arc<Mutex<Option<Config>>>,
    // A malformed dedicated startup must never grant ordinary model access.
    pub(crate) selected_only: bool,
    pub(crate) managed_source: bool,
}

struct Config {
    base: String,
    model: String,
    key: String,
    version: String,
    pending: VecDeque<Question>,
}

// A selection authorizes one settings generation. Never look up a new
// endpoint for an already submitted message, even if its URL looks the same.
#[derive(Clone)]
pub(crate) struct Selection {
    version: String,
    config: Arc<Mutex<Option<Config>>>,
}

// Bind a follow-up to the exact settings generation and accepted question.
// For new parts the authoritative partial specification lives in the checkpoint.
struct Question {
    session_id: String,
    target: Value,
    attempt_id: String,
    revision: i64,
    message_id: i64,
    text: String,
    earlier_text: Option<String>,
    // The managed tool loop pauses within this settings generation only.
    resume: Option<Value>,
}

const MAX_QUESTIONS: usize = 64;
const MAX_PRIOR_BYTES: usize = 2048;
const RESTART: &str = "模型设置已更改或追问已失效，请重新发送完整要求";
const LIMIT: &str = "首件追问已达轮数或长度上限，请在新消息中写明工件和完整尺寸";

impl Provider {
    pub fn new(enabled: bool) -> Self {
        let access = std::env::var_os("MARKER_PROVIDER_ACCESS_FILE")
            .filter(|_| enabled)
            .map(|path| {
                let meta = std::fs::metadata(&path).expect("Cannot stat provider access file");
                assert!(
                    meta.is_file() && meta.len() <= 256 && meta.permissions().mode() & 0o077 == 0,
                    "Use a private 0600 provider access file"
                );
                let token =
                    std::fs::read_to_string(path).expect("Cannot read provider access file");
                let token = token.trim();
                assert!(
                    token.len() >= 32 && token.bytes().all(|b| b.is_ascii_graphic()),
                    "Use a random access token of at least 32 characters"
                );
                hash(token.as_bytes())
            });
        Self {
            access,
            config: Default::default(),
            selected_only: crate::api::selected_provider_requested(),
            managed_source: false,
        }
    }
    // Local file builds require the workbench token, never a model selection.
    pub(crate) fn authorize_file(provider: Option<&Self>, headers: &HeaderMap) -> Result<()> {
        let provider = provider
            .filter(|p| p.managed_source && !p.selected_only)
            .filter(|_| {
                !headers.contains_key("x-provider-version")
                    && !headers.contains_key("x-selected-agent")
            })
            .ok_or_else(|| {
                Error::new(
                    403,
                    "managed_required",
                    "请使用本机受管建模入口并解锁工作台。",
                )
            })?;
        provider.authorize(headers)
    }

    fn authorize(&self, headers: &HeaderMap) -> Result<()> {
        let expected = self.access.as_ref().ok_or_else(|| {
            Error::new(
                403,
                "provider_off",
                "未启用模型设置，请管理员配置单人访问口令",
            )
        })?;
        if headers.get_all("x-workbench-access").iter().count() != 1
            || headers
                .get("x-workbench-access")
                .is_none_or(|v| hash(v.as_bytes()) != *expected)
        {
            return Err(Error::new(403, "provider_locked", "工作台访问口令无效"));
        }
        Ok(())
    }
    pub fn selected(&self, headers: &HeaderMap) -> Result<Option<Selection>> {
        let Some(version) = headers.get("x-provider-version") else {
            return Ok(None);
        };
        self.authorize(headers)?;
        let state = self.config.lock().unwrap();
        let current = state
            .as_ref()
            .filter(|c| {
                headers.get_all("x-provider-version").iter().count() == 1
                    && version.as_bytes() == c.version.as_bytes()
            })
            .ok_or_else(|| {
                Error::new(
                    409,
                    "provider_changed",
                    "模型设置已更改或已重启，请重新打开设置",
                )
            })?;
        Ok(Some(Selection {
            version: current.version.clone(),
            config: self.config.clone(),
        }))
    }
}

#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
enum Settings {
    Read,
    Clear,
    Save {
        base: String,
        model: String,
        key: String,
        #[serde(default)]
        share_source: bool,
    },
}

pub(crate) async fn settings(
    Extension(provider): Extension<Provider>,
    headers: HeaderMap,
    body: Bytes,
) -> Result<Json<Value>> {
    provider.authorize(&headers)?;
    let action: Settings =
        serde_json::from_slice(&body).map_err(|_| Error::invalid("设置格式错误"))?;
    let mut state = provider.config.lock().unwrap();
    match action {
        Settings::Read => (),
        Settings::Clear => *state = None,
        Settings::Save {
            base,
            model,
            key,
            share_source,
        } => {
            if share_source != provider.managed_source {
                return Err(Error::invalid("请确认是否允许按需发送选定的源码片段"));
            }
            let invalid = || Error::invalid("请输入 HTTPS Base URL，不含账号、查询或片段");
            let url = reqwest::Url::parse(&base).map_err(|_| invalid())?;
            if base.len() > 1024
                || !base.starts_with("https://")
                || url.scheme() != "https"
                || url.host().is_none()
                || !url.username().is_empty()
                || url.password().is_some()
                || url.query().is_some()
                || url.fragment().is_some()
                || base.contains(['@', '\\'])
                || !base.bytes().all(|b| b.is_ascii_graphic())
            {
                return Err(invalid());
            }
            let base = url.as_str().trim_end_matches('/').to_owned();
            if model.is_empty() || model.len() > 160 || !model.bytes().all(|b| b.is_ascii_graphic())
            {
                return Err(Error::invalid("请填写有效模型 ID"));
            }
            let key = if key.is_empty() {
                state
                    .as_ref()
                    .filter(|c| c.base == base)
                    .ok_or_else(|| Error::invalid("首次配置或更换地址必须重新输入 Key"))?
                    .key
                    .clone()
            } else {
                key
            };
            if key.len() > 2048 || !key.bytes().all(|b| b.is_ascii_graphic()) {
                return Err(Error::invalid("Key 格式错误"));
            }
            *state = Some(Config {
                base,
                model,
                key,
                version: uuid::Uuid::new_v4().to_string(),
                pending: VecDeque::new(),
            });
        }
    }
    let mut result = match state.as_ref() {
        None => json!({"configured":false}),
        Some(c) => json!({"configured":true,"base":c.base,"model":c.model,"version":c.version}),
    };
    if provider.managed_source {
        result["managed_source"] = json!(true);
    }
    if provider.selected_only {
        result["selected_only"] = json!(true);
    }
    Ok(Json(result))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Envelope<T> {
    decision: T,
}

enum Decision {
    Initial(Choice),
    Parameter(parameter::Decision),
}

// Keep the exact, settings-bound input even on the last turn, when a further
// question is no longer allowed. Never reconstruct it from conversation history.
struct Prepared {
    payload: Vec<u8>,
    input: Value,
    next: Option<Question>,
}

impl Config {
    fn remember(&mut self, sid: &str, next: Option<Question>) {
        self.pending.retain(|q| q.session_id != sid);
        if let Some(next) = next {
            if self.pending.len() == MAX_QUESTIONS {
                self.pending.pop_front();
            }
            self.pending.push_back(next);
        }
    }
}

impl Selection {
    pub(crate) fn can_resume(&self, sid: &str, id: &str) -> bool {
        self.config.lock().unwrap().as_ref().is_some_and(|c| {
            c.version == self.version
                && c.pending
                    .iter()
                    .any(|q| q.session_id == sid && q.attempt_id == id && q.resume.is_some())
        })
    }

    fn prepare(&self, id: &str, obs: &Value) -> std::result::Result<Prepared, &'static str> {
        let state = self.config.lock().unwrap();
        let config = state
            .as_ref()
            .filter(|c| c.version == self.version)
            .ok_or(RESTART)?;
        let sid = obs["session_id"].as_str().ok_or(RESTART)?;
        let text = obs["text"].as_str().ok_or(RESTART)?;
        let revision = obs["input_revision"].as_i64().ok_or(RESTART)?;
        let message_id = obs["message_id"].as_i64().ok_or(RESTART)?;
        let prior = &obs["clarification"];
        let mut input = json!({"text":text,"clarification":null});
        if let Some(parameters) = obs.get("parameters") {
            input["parameters"] = parameters.clone();
        }
        if let Some(drilling) = obs.get("drilling") {
            input["drilling"] = drilling.clone();
        }
        let previous = if prior.is_null() {
            None
        } else {
            // The observation checked the persisted link and question.
            // Only our own committed ask can authorize forwarding its input.
            let q = config
                .pending
                .iter()
                .find(|q| {
                    q.session_id == sid
                        && q.target == obs["target"]
                        && prior["attempt_id"] == q.attempt_id
                        && prior["message_id"] == q.message_id
                        && prior["text"] == q.text
                        && prior["input_revision"] == q.revision
                        && q.revision.checked_add(1) == Some(revision)
                })
                .ok_or(RESTART)?;
            if obs["parameters"]["pocket_depth_mm"].is_object() {
                input["clarification"] = json!({"question":prior["question"]});
            } else if obs.get("parameters").is_some() {
                input["clarification"] = json!({"text":q.text,"question":prior["question"]});
                if let Some(earlier) = &q.earlier_text {
                    input["clarification"]["earlier_text"] = json!(earlier);
                }
            } else {
                // Send only this tool's known numbers and remaining fields,
                // never the transcript, file contents or session identifiers.
                if !prior["tool"].is_string()
                    || !prior["known_mm"].is_object()
                    || !prior["missing"].is_array()
                {
                    return Err(RESTART);
                }
                creation::bind_answer(&mut input, prior);
            }
            Some(q)
        };
        // Only fixed parameter recipes use this prior-text format. Managed
        // requests keep their own bounded dialogue and tool observations.
        let previous_edit = previous.filter(|_| obs.get("parameters").is_some());
        let next = (previous_edit.is_none_or(|q| q.earlier_text.is_none())
            && text.len() + previous.map_or(0, |q| q.text.len()) <= MAX_PRIOR_BYTES)
            .then(|| Question {
                session_id: sid.into(),
                target: obs["target"].clone(),
                attempt_id: id.into(),
                revision,
                message_id,
                text: text.into(),
                earlier_text: previous_edit.map(|q| q.text.clone()),
                resume: None,
            });
        let mut request = json!({
            "base":config.base,"key":config.key,"model":config.model,"input":input,"stream":true
        });
        // Private transport hint. The model sees the original evidence and
        // the narrowed schema, never the archive or authorization metadata.
        if let Some(parameter) = parameter::absolute_answer(obs) {
            request["absolute_parameter"] = json!(parameter);
        }
        let payload = serde_json::to_vec(&request).unwrap();
        Ok(Prepared {
            payload,
            input,
            next,
        })
    }
}

#[cfg(feature = "pcb-inspect")]
async fn decide(payload: Vec<u8>) -> std::result::Result<Vec<u8>, &'static str> {
    transport(payload, None).await.map(|output| output.raw)
}

async fn transport(
    payload: Vec<u8>,
    streaming: Option<(&live::Turn, &Selection)>,
) -> std::result::Result<live::Output, &'static str> {
    let mut cmd = tokio::process::Command::new("python3");
    cmd.env_clear().env("PATH", "/usr/local/bin:/usr/bin:/bin");
    if let Some(ca) = std::env::var_os("SSL_CERT_FILE") {
        cmd.env("SSL_CERT_FILE", ca);
    }
    let io = async {
        let mut child = cmd
            .args(["-I", "-c", include_str!("responses.py")])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()?;
        child.stdin.take().unwrap().write_all(&payload).await?;
        if let Some((turn, selection)) = streaming {
            let output = live::read(child.stdout.take().unwrap(), turn, selection).await;
            match output {
                Err(reason) => Ok::<_, std::io::Error>(Err(reason)),
                Ok(output) => Ok(Ok((child.wait().await?, output))),
            }
        } else {
            let out = child.wait_with_output().await?;
            Ok(Ok((
                out.status,
                Some(live::Output {
                    raw: out.stdout,
                    comment: None,
                }),
            )))
        }
    };
    let (status, output) = tokio::time::timeout(Duration::from_secs(25), io)
        .await
        .map_err(|_| "timeout")?
        .map_err(|_| "start")??;
    match status.code() {
        Some(0) => output.ok_or("incomplete"),
        Some(1) => Err("network"),
        Some(2) => Err("timeout"),
        Some(3) => Err("denied"),
        Some(4) => Err("format"),
        Some(5) => Err("authentication"),
        Some(6) => Err("limit"),
        Some(7) => Err("incomplete"),
        Some(8) => Err("refused"),
        _ => Err("unknown"),
    }
}

fn transport_message(reason: &str) -> &'static str {
    match reason {
        RESTART => RESTART,
        "network" => "HTTPS 连接失败，请检查地址和证书",
        "timeout" => "模型请求超时",
        "denied" => "模型服务拒绝请求，请检查地址和模型 ID",
        "format" => "模型响应格式错误",
        "authentication" => "模型服务认证或授权失败，请检查 Key 和模型权限",
        "limit" => "模型达到输出上限（max_output_tokens），未完成决策",
        "incomplete" => "模型输出未完成",
        "refused" => "模型拒绝了本次请求",
        "start" => "无法启动 HTTPS 客户端",
        _ => "模型请求客户端异常退出",
    }
}

pub(crate) async fn dispatch(
    store: Arc<Store>,
    id: String,
    selected: Selection,
    editing: bool,
) -> Result<()> {
    let obs = crate::api::run(store.clone(), {
        let id = id.clone();
        move |s| {
            if editing {
                parameter::observation(s, &id)
            } else {
                s.project_observation(&id)
            }
        }
    })
    .await;
    // Admission has already committed. A broken binding also needs to finish
    // the attempt so it cannot leave this project's writer occupied.
    let prepared = obs
        .as_ref()
        .map_err(|_| RESTART)
        .and_then(|o| selected.prepare(&id, o));
    let live = if let Ok(row) = &obs {
        Some(live::Turn::begin(
            &store,
            &id,
            row["input_revision"].as_i64().ok_or_else(Error::missing)?,
        )?)
    } else {
        None
    };
    let (decision, next) = match prepared {
        Ok(Prepared {
            payload,
            input,
            next,
        }) => (
            transport(
                payload,
                Some((live.as_ref().ok_or_else(Error::missing)?, &selected)),
            )
            .await
            .map_err(transport_message)
            .map(|output| (output.raw, input)),
            next,
        ),
        Err(reason) => (Err(reason), None),
    };
    crate::api::run(store, move |s| {
        let mut conn = s.connection()?;
        let tx = conn.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        let revision = match &obs {
            Ok(obs) => obs["input_revision"].as_i64(),
            Err(_) => store::attempt(&tx, &id)?["input_revision"].as_i64(),
        }
        .ok_or_else(Error::missing)?;
        let row = store::fence(&tx, &id, revision, true)?;
        if !row["checkpoint"].is_null() {
            return Err(Error::invalid("已有决策"));
        }
        let sid = row["session_id"].as_str().ok_or_else(Error::missing)?;
        let decision = decision.and_then(|(raw, input)| {
            let expected = obs.as_ref().map_err(|_| RESTART)?;
            if editing {
                parameter::resolve(s, &tx, &row, expected, &raw).map(Decision::Parameter)
            } else {
                if s.project_observation_in(&tx, &id).as_ref().ok() != Some(expected) {
                    return Err(RESTART);
                }
                creation::resolve(&raw, &input).map(Decision::Initial)
            }
        });
        // Recheck after HTTPS. Publish a pending binding only with a committed
        // ask, while settings and the next reader are still excluded.
        let mut state = selected.config.lock().unwrap();
        let current = state.as_mut().filter(|c| c.version == selected.version);
        let decision = match decision {
            _ if current.is_none() => Err(RESTART),
            Ok(Decision::Initial(Choice::Call(_, InitialPlan::Ask { .. }))) if next.is_none() => {
                Err(LIMIT)
            }
            Ok(Decision::Parameter(parameter::Decision::Ask(_))) if next.is_none() => {
                Err("改参追问已达上限，请重新写明一项参数和带 mm 的目标值")
            }
            other => other,
        };
        let asked = matches!(
            decision,
            Ok(Decision::Initial(Choice::Call(_, InitialPlan::Ask { .. }))
                | Decision::Parameter(parameter::Decision::Ask(_)))
        );
        let reply = |reason: &str| {
            let event = json!({
                "input_revision": revision, "stage": "scripted_reply",
                "message": format!("消息已保存，未创建模型。{reason}。")
            });
            store::event(&tx, sid, &id, None, "progress", event)
        };
        match decision {
            Ok(Decision::Parameter(action)) => {
                if matches!(action, parameter::Decision::NoAction) {
                    reply("未识别出单项改参要求，可在「参数」中手动调整")?;
                }
                parameter::apply(s, &tx, &row, action)?;
            }
            Ok(Decision::Initial(Choice::Call(tool, plan))) => {
                apply_initial(s, &tx, &row, plan, InitialOrigin::Model(tool))?;
            }
            Ok(Decision::Initial(Choice::Reply(text))) => {
                store::event(
                    &tx,
                    sid,
                    &id,
                    None,
                    "progress",
                    json!({
                        "input_revision":revision, "stage":"scripted_reply",
                        "message":format!("模型回复（未建模） · {text}"),
                    }),
                )?;
                store::finish_attempt(&tx, &id, sid, "completed")?;
            }
            Err(reason) => {
                reply(reason)?;
                store::finish_attempt(&tx, &id, sid, "failed")?;
            }
        }
        tx.commit()?;
        if let Some(config) = current {
            config.remember(sid, if asked { next } else { None });
        }
        Ok(())
    })
    .await
}

#[cfg(test)]
fn washer_call(arguments: &str, input: &Value) -> std::result::Result<Choice, &'static str> {
    creation::resolve(
        &serde_json::to_vec(&json!({"tool":"create_square_washer","arguments":arguments})).unwrap(),
        input,
    )
}

#[test]
fn only_named_valid_washer_decisions() {
    let input =
        json!({"text":"做边长47.5毫米厚3.4毫米中心孔直径6.2毫米的方垫片","clarification":null});
    let raw = r#"{"side_mm":47.5,"thickness_mm":3.4,"hole_diameter_mm":6.2}"#;
    assert!(washer_call(raw, &input).is_ok());
    for invalid in [
        "6.201",
        "6.2000000000000000000000000000000010",
        "62e-1",
        "6.2e00",
        "43.510",
        "1.9900",
        "-1",
        r#""6.200""#,
    ] {
        assert!(washer_call(&raw.replace("6.2", invalid), &input).is_err());
    }
    assert!(washer_call("[47,6,3]", &input).is_err());
    assert!(matches!(
        washer_call(
            r#"{"side_mm":47.5,"thickness_mm":3.4,"hole_diameter_mm":null}"#,
            &json!({"text":"边长47.5毫米厚3.4毫米的方垫片","clarification":null})
        ),
        Ok(Choice::Call(_, InitialPlan::Ask { .. }))
    ));
}

#[test]
fn padded_provider_dimensions_preserve_the_exact_washer() {
    let raw = r#"{"side_mm":47.5100,"thickness_mm":3.000,"hole_diameter_mm":6.200}"#;
    let dimensions = serde_json::from_str::<crate::source_project::ProjectDimensions>(raw).unwrap();
    assert!(dimensions.goal().is_err(), "local protocol stays strict");
    let input = json!({"text":"方垫片，边长47.51，厚3，孔径6.2","clarification":null});
    let Ok(Choice::Call(_, InitialPlan::Create(dimensions))) = washer_call(raw, &input) else {
        panic!("expected a valid padded washer");
    };
    assert_eq!(
        dimensions.goal().unwrap().files()["dimensions.py"],
        "SIDE_MM = 47.51\nHOLE_DIAMETER_MM = 6.2\nTHICKNESS_MM = 3\n"
    );
}
