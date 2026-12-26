//! Stage the API-frozen source for an isolated build. The coordinator never executes CAD code.
#[path = "cad_agent/source.rs"]
mod source;
use reqwest::blocking::{Client, Response};
use serde::Deserialize;
use serde_json::Value;
use std::{env, error::Error, path::PathBuf, time::Duration};

type Result<T> = std::result::Result<T, Box<dyn Error>>;

#[derive(Deserialize)]
struct Attempt {
    input_revision: i64,
    base_preview_id: Option<String>,
    goal: String,
    workspace_path: PathBuf,
    state: String,
    checkpoint: Option<Value>,
}

struct Api {
    url: String,
    client: Client,
}

impl Api {
    fn get(&self, path: &str) -> Result<Response> {
        Ok(self
            .client
            .get(format!("{}{path}", self.url))
            .timeout(Duration::from_secs(30))
            .send()?
            .error_for_status()?)
    }

    fn post(&self, path: &str, body: Value) -> Result<Response> {
        Ok(self
            .client
            .post(format!("{}{path}", self.url))
            .timeout(Duration::from_secs(30))
            .json(&body)
            .send()?)
    }
}

fn main() {
    match run() {
        Ok(true) => {}
        Ok(false) => std::process::exit(2),
        Err(error) => {
            eprintln!("cad-agent: {error}");
            let mut detail = error.source();
            while let Some(cause) = detail {
                eprintln!("  {cause}");
                detail = cause.source();
            }
            std::process::exit(1);
        }
    }
}

fn run() -> Result<bool> {
    if env::args().skip(1).eq(["plan"]) {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?;
        return runtime
            .block_on(marker_m1::run_project_harness())
            .map(|()| true)
            .map_err(Into::into);
    }
    if env::args().skip(1).eq(["stage"]) {
        return source::serve_stage().map(|()| true);
    }
    let mut api_url = None;
    let mut api_socket = None;
    let mut workspace_override = None;
    let mut attempt_id = None;
    let mut args = env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--api" => api_url = Some(args.next().ok_or("--api requires a URL")?),
            "--api-socket" => {
                api_socket = Some(PathBuf::from(
                    args.next().ok_or("--api-socket requires a pathname")?,
                ))
            }
            "--workspace" => {
                workspace_override = Some(PathBuf::from(
                    args.next().ok_or("--workspace requires a pathname")?,
                ))
            }
            "--attempt" => attempt_id = Some(args.next().ok_or("--attempt requires an ID")?),
            "--help" | "-h" => {
                println!("cad-agent stage");
                println!("cad-agent --api URL --attempt ID [--api-socket PATH --workspace PATH]");
                return Ok(true);
            }
            _ => return Err(format!("unknown argument: {arg}").into()),
        }
    }

    // The build RPC includes model deliberation and any further tool runs.
    // Its lifetime belongs to the supervisor. Bound connection setup and the
    // ordinary metadata RPCs independently.
    let mut client = Client::builder()
        .connect_timeout(Duration::from_secs(30))
        .timeout(None);
    if let Some(socket) = api_socket {
        client = client.unix_socket(socket);
    }
    let api = Api {
        url: api_url
            .ok_or("--api is required")?
            .trim_end_matches('/')
            .to_owned(),
        client: client.build()?,
    };
    let attempt_id = attempt_id.ok_or("--attempt is required")?;
    let attempt_path = format!("/v1/attempts/{attempt_id}");
    let attempt: Attempt = api.get(&attempt_path)?.json()?;
    if attempt.state != "running" {
        return Err("Attempt must be running".into());
    }
    let workspace = workspace_override
        .as_deref()
        .unwrap_or(&attempt.workspace_path);
    source::run(&api, &attempt_path, &attempt, workspace)
}
