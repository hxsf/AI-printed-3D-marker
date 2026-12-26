//! Explicit single-owner, process-local Responses configuration.
use crate::{
    snapshot::hash,
    store::{Error, Result, Store},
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
mod history;
pub(crate) mod live;
pub(crate) mod model_context;
pub(crate) mod questions;
pub(crate) mod source;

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
}

// A selection authorizes one settings generation. Never look up a new
// endpoint for an already submitted message, even if its URL looks the same.
#[derive(Clone)]
pub(crate) struct Selection {
    version: String,
    defaults: Option<Value>,
    answer: Option<Question>,
    config: Arc<Mutex<Option<Config>>>,
}

// Bind a follow-up to the exact settings generation and accepted question.
#[derive(Clone)]
struct Question {
    session_id: String,
    target: Value,
    attempt_id: String,
    revision: i64,
    message_id: i64,
    resume: Option<Value>,
}

const RESTART: &str = "模型设置已更改或追问已失效，请重新发送完整要求";

impl Provider {
    pub fn new() -> Self {
        let access = std::env::var_os("MARKER_PROVIDER_ACCESS_FILE").map(|path| {
            let meta = std::fs::metadata(&path).expect("Cannot stat provider access file");
            assert!(
                meta.is_file() && meta.len() <= 256 && meta.permissions().mode() & 0o077 == 0,
                "Use a private 0600 provider access file"
            );
            let token = std::fs::read_to_string(path).expect("Cannot read provider access file");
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
    // Explicit file builds and parameter edits require workbench access only.
    pub(crate) fn authorize_workbench(provider: Option<&Self>, headers: &HeaderMap) -> Result<()> {
        let provider = provider
            .filter(|_| !headers.contains_key("x-provider-version"))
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
    fn matches_version(headers: &HeaderMap, settings: &Config) -> bool {
        headers.get_all("x-provider-version").iter().count() == 1
            && headers
                .get("x-provider-version")
                .is_some_and(|v| v.as_bytes() == settings.version.as_bytes())
    }

    // Match the current browser grant without reading the key, granting a
    // selection, or revealing whether settings exist before unlock.
    pub(crate) fn runtime_status(&self, headers: &HeaderMap) -> &'static str {
        if self.authorize(headers).is_err() {
            return "locked";
        }
        let Ok(settings) = self.config.lock() else {
            return "unknown";
        };
        let Some(settings) = settings.as_ref() else {
            return "unconfigured";
        };
        if Self::matches_version(headers, settings) {
            "configured"
        } else {
            "stale"
        }
    }

    pub fn selected(&self, headers: &HeaderMap) -> Result<Option<Selection>> {
        if !headers.contains_key("x-provider-version") {
            return Ok(None);
        }
        self.authorize(headers)?;
        let state = self.config.lock().unwrap();
        let current = state
            .as_ref()
            .filter(|c| Self::matches_version(headers, c))
            .ok_or_else(|| {
                Error::new(
                    409,
                    "provider_changed",
                    "模型设置已更改或已重启，请重新打开设置",
                )
            })?;
        Ok(Some(Selection {
            version: current.version.clone(),
            defaults: None,
            answer: None,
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
    axum::extract::State(store): axum::extract::State<Arc<Store>>,
    Extension(provider): Extension<Provider>,
    headers: HeaderMap,
    body: Bytes,
) -> Result<Json<Value>> {
    provider.authorize(&headers)?;
    let action: Settings =
        serde_json::from_slice(&body).map_err(|_| Error::invalid("设置格式错误"))?;
    crate::api::run(store, move |s| apply(s, &provider, action)).await
}

fn apply(store: &Store, provider: &Provider, action: Settings) -> Result<Json<Value>> {
    // Keep database -> configuration lock order consistent with plan admission.
    let db = store.connection()?;
    let mut state = provider.config.lock().unwrap();
    match action {
        Settings::Read => (),
        Settings::Clear => {
            db.execute("DELETE FROM model_questions", [])?;
            *state = None;
        }
        Settings::Save {
            base,
            model,
            key,
            share_source,
        } => {
            if !share_source {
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
            let next = Config {
                base,
                model,
                key,
                version: uuid::Uuid::new_v4().to_string(),
            };
            next.activate(&db, state.is_none())?;
            *state = Some(next);
        }
    }
    let mut result = match state.as_ref() {
        None => json!({"configured":false}),
        Some(c) => json!({"configured":true,"base":c.base,"model":c.model,"version":c.version}),
    };
    result["managed_source"] = json!(true);
    Ok(Json(result))
}

async fn transport(
    payload: Vec<u8>,
    emit: impl FnMut(&str, &str, Option<&str>) -> std::result::Result<(), &'static str>,
) -> std::result::Result<live::Output, &'static str> {
    let mut cmd = tokio::process::Command::new("python3");
    cmd.env_clear().env("PATH", "/usr/local/bin:/usr/bin:/bin");
    if let Some(ca) = std::env::var_os("SSL_CERT_FILE") {
        cmd.env("SSL_CERT_FILE", ca);
    }
    let mut child = cmd
        .args(["-I", "-c", include_str!("responses.py")])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true)
        .spawn()
        .map_err(|_| "start")?;
    tokio::time::timeout(
        Duration::from_secs(15),
        child.stdin.take().unwrap().write_all(&payload),
    )
    .await
    .map_err(|_| "timeout")?
    .map_err(|_| "start")?;
    // A live stream can last longer than any single network read. The child
    // is dropped on cancellation; never retry a provider call in transit.
    let output = live::read(child.stdout.take().unwrap(), emit).await?;
    let status = tokio::time::timeout(Duration::from_secs(15), child.wait())
        .await
        .map_err(|_| "timeout")?
        .map_err(|_| "start")?;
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
