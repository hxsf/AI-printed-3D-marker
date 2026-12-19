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
    os::unix::fs::PermissionsExt,
    process::Stdio,
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::io::AsyncWriteExt;

#[derive(Clone)]
pub(crate) struct Provider {
    access: Option<String>,
    config: Arc<Mutex<Option<Config>>>,
}
#[derive(Clone)]
pub(crate) struct Config {
    base: String,
    model: String,
    key: String,
    version: String,
}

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
    pub fn selected(&self, headers: &HeaderMap) -> Result<Option<Config>> {
        let Some(version) = headers.get("x-provider-version") else {
            return Ok(None);
        };
        self.authorize(headers)?;
        self.config
            .lock()
            .unwrap()
            .clone()
            .filter(|c| version.as_bytes() == c.version.as_bytes())
            .map(Some)
            .ok_or_else(|| {
                Error::new(
                    409,
                    "provider_changed",
                    "模型设置已更改或已重启，请重新打开设置",
                )
            })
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
struct Envelope {
    decision: ProjectAction,
}

fn parse_decision(raw: &[u8]) -> std::result::Result<ProjectAction, &'static str> {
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
        }
        _ => (),
    }
    Ok(action)
}

async fn decide(c: Config, obs: &Value) -> std::result::Result<ProjectAction, &'static str> {
    let prior = &obs["clarification"];
    let input = json!({"text":obs["text"],"clarification":if prior.is_null(){Value::Null}else{json!({"text":prior["text"],"question":prior["question"]})}});
    let payload =
        serde_json::to_vec(&json!({"base":c.base,"key":c.key,"model":c.model,"input":input}))
            .unwrap();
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
        Some(0) => parse_decision(&out.stdout),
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

pub(crate) async fn dispatch(store: Arc<Store>, id: String, config: Config) -> Result<()> {
    let obs = crate::api::run(store.clone(), {
        let id = id.clone();
        move |s| s.project_observation(&id)
    })
    .await?;
    let revision = obs["input_revision"].as_i64().ok_or_else(Error::missing)?;
    let decision = decide(config, &obs).await;
    crate::api::run(store, move |s| {
        let mut conn = s.connection()?;
        let tx = conn.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        let row = store::fence(&tx, &id, revision, true)?;
        if !row["checkpoint"].is_null() {
            return Err(Error::invalid("首件已有决策"));
        }
        match decision {
            Ok(action) => {
                let input = ProjectDecisionInput { input_revision: revision, decision: action };
                if s.accept_project_decision_in(&tx, &id, input)?.is_some() {
                    tx.execute(
                        "INSERT INTO remote_worker_jobs(attempt_id,kind) VALUES (?1,'initial_square_washer')",
                        [&id],
                    )?;
                }
            }
            Err(reason) => {
                let sid = row["session_id"].as_str().ok_or_else(Error::missing)?;
                let event = json!({
                    "input_revision": revision, "stage": "scripted_reply",
                    "message": format!("{reason}，消息已保存，未创建模型")
                });
                store::event(&tx, sid, &id, None, "progress", event)?;
                store::finish_attempt(&tx, &id, sid, "failed")?;
            }
        }
        tx.commit()?;
        Ok(())
    }).await
}

#[test]
fn only_named_valid_washer_decisions() {
    let raw = r#"{"decision":{"create":{"dimensions":{"side_mm":47.5,"thickness_mm":3.4,"hole_diameter_mm":6.2}}}}"#;
    assert!(parse_decision(raw.as_bytes()).is_ok());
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
        assert!(parse_decision(raw.replace("6.2", invalid).as_bytes()).is_err());
    }
    assert!(parse_decision(br#"{"decision":{"create":{"dimensions":[47,6,3]}}}"#).is_err());
    assert!(
        parse_decision(br#"{"decision":{"ask":{"need":"initial_project_dimensions"}}}"#).is_ok()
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
    let Ok(ProjectAction::Create { dimensions }) = parse_decision(raw) else {
        panic!("expected a valid padded washer");
    };
    assert_eq!(
        dimensions.goal().unwrap().files()["dimensions.py"],
        "SIDE_MM = 47.51\nHOLE_DIAMETER_MM = 6.2\nTHICKNESS_MM = 3\n",
    );
}
