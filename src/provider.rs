//! Explicit single-owner, process-local Responses configuration.
use crate::{
    project_dialogue::{ProjectAction, ProjectDecisionInput},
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
mod initial;
mod parameter;
pub(crate) use parameter::{interrupted_edits, proposal};

#[derive(Clone)]
pub(crate) struct Provider {
    access: Option<String>,
    config: Arc<Mutex<Option<Config>>>,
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
pub(crate) struct Selection {
    version: String,
    config: Arc<Mutex<Option<Config>>>,
}

// The fixed ask decision contains no partial dimensions. Keep just the two
// inputs needed to supply three dimensions separately. No transcript scan.
struct Question {
    session_id: String,
    target: Value,
    attempt_id: String,
    revision: i64,
    message_id: i64,
    text: String,
    earlier_text: Option<String>,
}

const MAX_QUESTIONS: usize = 64;
const MAX_PRIOR_BYTES: usize = 2048;
const RESTART: &str = "模型设置已更改或追问已失效，请重新发送完整的方垫片要求";
const LIMIT: &str = "首件追问已达轮数或长度上限，请在新消息中写明方垫片边长、厚度和中心通孔直径";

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
        }
    }
    fn authorize(&self, headers: &HeaderMap) -> Result<()> {
        let expected = self.access.as_ref().ok_or_else(|| {
            Error::new(
                403,
                "provider_off",
                "未启用模型设置，请管理员配置单人访问口令",
            )
        })?;
        if headers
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
            .filter(|c| version.as_bytes() == c.version.as_bytes())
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
        Settings::Save { base, model, key } => {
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
    Ok(Json(match state.as_ref() {
        None => json!({"configured":false}),
        Some(c) => json!({"configured":true,"base":c.base,"model":c.model,"version":c.version}),
    }))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Envelope<T = ProjectAction> {
    decision: T,
}

enum Decision {
    Initial(ProjectAction),
    Parameter(parameter::Decision),
}

// Keep the exact, settings-bound input even on the last turn, when a further
// question is no longer allowed. Never reconstruct it from conversation history.
struct Prepared {
    payload: Vec<u8>,
    input: Value,
    next: Option<Question>,
}

fn parse_decision(raw: &[u8], input: &Value) -> std::result::Result<ProjectAction, &'static str> {
    const INVALID: &str = "模型决策格式错误";
    // Serde structs can also deserialize from positional arrays. Require the
    // named object contract, then decode the original bytes (not a Value).
    let value: Value = serde_json::from_slice(raw).map_err(|_| INVALID)?;
    let d = &value["decision"];
    if !(d["create"]["dimensions"].is_object() || d["ask"].is_object() || d == "no_action") {
        return Err(INVALID);
    }
    let mut action = serde_json::from_slice::<Envelope>(raw)
        .map_err(|_| INVALID)?
        .decision;
    match &mut action {
        ProjectAction::Ask { need } if !need.is_initial_project() => return Err(INVALID),
        ProjectAction::Create { dimensions } => {
            dimensions.trim_fractional_zeros().map_err(|_| INVALID)?;
            dimensions.goal().map_err(|_| "尺寸不符合方垫片约束")?;
            initial::verify(input, &d["create"]["dimensions"])?;
        }
        _ => (),
    }
    Ok(action)
}

impl Selection {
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
            input["clarification"] = json!({"text":q.text,"question":prior["question"]});
            if let Some(earlier) = &q.earlier_text {
                input["clarification"]["earlier_text"] = json!(earlier);
            }
            Some(q)
        };
        let next = (previous.is_none_or(|q| q.earlier_text.is_none())
            && text.len() + previous.map_or(0, |q| q.text.len()) <= MAX_PRIOR_BYTES)
            .then(|| Question {
                session_id: sid.into(),
                target: obs["target"].clone(),
                attempt_id: id.into(),
                revision,
                message_id,
                text: text.into(),
                earlier_text: previous.map(|q| q.text.clone()),
            });
        let payload = serde_json::to_vec(&json!({
            "base":config.base,"key":config.key,"model":config.model,"input":input
        }))
        .unwrap();
        Ok(Prepared {
            payload,
            input,
            next,
        })
    }
}

async fn decide(payload: Vec<u8>) -> std::result::Result<Vec<u8>, &'static str> {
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
        child.wait_with_output().await
    };
    let out = tokio::time::timeout(Duration::from_secs(25), io)
        .await
        .map_err(|_| "模型请求超时")?
        .map_err(|_| "无法启动 HTTPS 客户端")?;
    match out.status.code() {
        Some(0) => Ok(out.stdout),
        Some(1) => Err("HTTPS 连接失败，请检查地址和证书"),
        Some(2) => Err("模型请求超时"),
        Some(3) => Err("模型服务拒绝请求，请检查地址和模型 ID"),
        Some(4) => Err("模型响应格式错误"),
        Some(5) => Err("模型服务认证或授权失败，请检查 Key 和模型权限"),
        Some(6) => Err("模型达到输出上限（max_output_tokens），未完成决策"),
        Some(7) => Err("模型输出未完成"),
        Some(8) => Err("模型拒绝了本次请求"),
        _ => Err("模型请求客户端异常退出"),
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
    let (decision, next) = match prepared {
        Ok(Prepared {
            payload,
            input,
            next,
        }) => (decide(payload).await.map(|raw| (raw, input)), next),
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
                parse_decision(&raw, &input).map(Decision::Initial)
            }
        });
        // Recheck after HTTPS. Publish a pending binding only with a committed
        // ask, while settings and the next reader are still excluded.
        let mut state = selected.config.lock().unwrap();
        let current = state.as_mut().filter(|c| c.version == selected.version);
        let decision = match decision {
            _ if current.is_none() => Err(RESTART),
            Ok(Decision::Initial(ProjectAction::Ask { .. })) if next.is_none() => Err(LIMIT),
            Ok(Decision::Parameter(parameter::Decision::Ask(_))) if next.is_none() => {
                Err("改参追问已达上限，请重新写明一项参数和带 mm 的目标值")
            }
            other => other,
        };
        let asked = matches!(
            decision,
            Ok(Decision::Initial(ProjectAction::Ask { .. })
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
            Ok(Decision::Initial(action)) => {
                if matches!(action, ProjectAction::NoAction) {
                    reply("模型未识别出可执行的中心通孔方垫片要求")?;
                }
                let input = ProjectDecisionInput {
                    input_revision: revision,
                    decision: action,
                };
                if s.accept_project_decision_in(&tx, &id, input)?.is_some() {
                    tx.execute(
                        "INSERT INTO remote_worker_jobs(attempt_id,kind)
                         VALUES (?1,'initial_square_washer')",
                        [&id],
                    )?;
                }
            }
            Err(reason) => {
                reply(reason)?;
                store::finish_attempt(&tx, &id, sid, "failed")?;
            }
        }
        tx.commit()?;
        if let Some(config) = current {
            config.pending.retain(|q| q.session_id != sid);
            if asked && let Some(next) = next {
                if config.pending.len() == MAX_QUESTIONS {
                    config.pending.pop_front();
                }
                config.pending.push_back(next);
            }
        }
        Ok(())
    })
    .await
}

#[test]
fn only_named_valid_washer_decisions() {
    let input =
        json!({"text":"做边长47.5毫米厚3.4毫米中心孔直径6.2毫米的方垫片","clarification":null});
    let raw = r#"{"decision":{"create":{"dimensions":{"side_mm":47.5,"thickness_mm":3.4,"hole_diameter_mm":6.2}}}}"#;
    assert!(parse_decision(raw.as_bytes(), &input).is_ok());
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
        assert!(parse_decision(raw.replace("6.2", invalid).as_bytes(), &input).is_err());
    }
    assert!(
        parse_decision(
            br#"{"decision":{"create":{"dimensions":[47,6,3]}}}"#,
            &input
        )
        .is_err()
    );
    assert!(
        parse_decision(
            br#"{"decision":{"ask":{"need":"initial_project_dimensions"}}}"#,
            &input
        )
        .is_ok()
    );
}

#[test]
fn padded_provider_dimensions_preserve_the_exact_washer() {
    let raw = br#"{"decision":{"create":{"dimensions":{"side_mm":47.5100,"thickness_mm":3.000,"hole_diameter_mm":6.200}}}}"#;
    let ProjectAction::Create { dimensions } =
        serde_json::from_slice::<Envelope>(raw).unwrap().decision
    else {
        panic!("expected a create decision");
    };
    assert!(dimensions.goal().is_err(), "local protocol stays strict");
    let input = json!({"text":"方垫片，边长47.51，厚3，孔径6.2","clarification":null});
    let Ok(ProjectAction::Create { dimensions }) = parse_decision(raw, &input) else {
        panic!("expected a valid padded washer");
    };
    assert_eq!(
        dimensions.goal().unwrap().files()["dimensions.py"],
        "SIDE_MM = 47.51\nHOLE_DIAMETER_MM = 6.2\nTHICKNESS_MM = 3\n",
    );
}
