//! Contract test driver. No LLM, CAD kernel, Docker supervisor, or recovery logic.
use base64::{Engine, engine::general_purpose::STANDARD};
use reqwest::blocking::Client;
use serde_json::{Value, json};
use std::{
    env,
    error::Error,
    fs,
    io::{self, Write},
    path::PathBuf,
    time::Duration,
};

const SOURCE: &str = include_str!("../../fixtures/contract/tetrahedron.py");
const V1: &str = include_str!("../../fixtures/contract/tetrahedron-v1.stl");
const V2: &str = include_str!("../../fixtures/contract/tetrahedron-v2.stl");

fn main() {
    match run() {
        Ok(true) => {}
        Ok(false) => std::process::exit(2),
        Err(error) => {
            eprintln!("fake-agent: {error}");
            std::process::exit(1);
        }
    }
}

fn run() -> Result<bool, Box<dyn Error>> {
    let mut api = None;
    let mut attempt_id = None;
    let mut variant = "v1".to_owned();
    let mut wait_stdin = false;
    let mut args = env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--api" => api = Some(args.next().ok_or("--api requires a URL")?),
            "--attempt" => attempt_id = Some(args.next().ok_or("--attempt requires an ID")?),
            "--variant" => variant = args.next().ok_or("--variant requires v1 or v2")?,
            "--wait-stdin" => wait_stdin = true,
            "--help" | "-h" => {
                println!(
                    "fake-agent --api URL --attempt ID [--variant v1|v2] [--wait-stdin]\n\
                    Submit a synthetic, test-only STL over HTTP. --wait-stdin prints READY,\n\
                    then waits for a newline before submitting. Output: {{status, body}}.\n\
                    Exit codes: 0 accepted, 2 HTTP rejection, 1 driver error."
                );
                return Ok(true);
            }
            _ => return Err(format!("unknown argument: {arg}").into()),
        }
    }
    let api = api.ok_or("--api is required")?;
    let api = api.trim_end_matches('/');
    let attempt_id = attempt_id.ok_or("--attempt is required")?;
    let (stl, edge_mm) = match variant.as_str() {
        "v1" => (V1, 10),
        "v2" => (V2, 20),
        _ => return Err("--variant must be v1 or v2".into()),
    };
    let client = Client::builder().timeout(Duration::from_secs(15)).build()?;
    let attempt: Value = client
        .get(format!("{api}/v1/attempts/{attempt_id}"))
        .send()?
        .error_for_status()?
        .json()?;
    let revision = attempt["input_revision"]
        .as_i64()
        .ok_or("missing input_revision")?;
    let workspace = PathBuf::from(
        attempt["workspace_path"]
            .as_str()
            .ok_or("missing workspace_path")?,
    );
    // The API allocates this directory. Only the per-attempt scratch files are written.
    fs::write(workspace.join("model.stl"), stl)?;
    fs::write(workspace.join("source.py"), SOURCE)?;
    if wait_stdin {
        println!("READY");
        io::stdout().flush()?;
        if io::stdin().read_line(&mut String::new())? == 0 {
            return Err("stdin closed before release; no preview submitted".into());
        }
    }
    let response = client
        .post(format!("{api}/v1/attempts/{attempt_id}/previews"))
        .json(&json!({
            "input_revision": revision,
            "source_python": SOURCE,
            "parameters": {"fixture_only": true, "edge_mm": edge_mm},
            "geometry_refs": [
                {"kind": "part", "entity_id": "tetrahedron"},
                {"kind": "face", "entity_id": "base"},
                {"kind": "edge", "entity_id": "x_axis"}
            ],
            "stl_base64": STANDARD.encode(fs::read(workspace.join("model.stl"))?)
        }))
        .send()?;
    let status = response.status();
    let body: Value = response.json()?;
    println!("{}", json!({"status": status.as_u16(), "body": body}));
    Ok(status.is_success())
}
