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

macro_rules! snapshot_files {
    ($variant:literal) => {
        &[
            (
                "manifest.json",
                include_bytes!(concat!(
                    "../../fixtures/cad-snapshots/",
                    $variant,
                    "/manifest.json"
                )) as &[u8],
            ),
            (
                "geometry-index.json",
                include_bytes!(concat!(
                    "../../fixtures/cad-snapshots/",
                    $variant,
                    "/geometry-index.json"
                )) as &[u8],
            ),
            (
                "model.brep",
                include_bytes!(concat!(
                    "../../fixtures/cad-snapshots/",
                    $variant,
                    "/model.brep"
                )) as &[u8],
            ),
            (
                "model.glb",
                include_bytes!(concat!(
                    "../../fixtures/cad-snapshots/",
                    $variant,
                    "/model.glb"
                )) as &[u8],
            ),
            (
                "model.step",
                include_bytes!(concat!(
                    "../../fixtures/cad-snapshots/",
                    $variant,
                    "/model.step"
                )) as &[u8],
            ),
            (
                "model.stl",
                include_bytes!(concat!(
                    "../../fixtures/cad-snapshots/",
                    $variant,
                    "/model.stl"
                )) as &[u8],
            ),
            (
                "references/edge.json",
                include_bytes!(concat!(
                    "../../fixtures/cad-snapshots/",
                    $variant,
                    "/references/edge.json"
                )) as &[u8],
            ),
            (
                "references/face.json",
                include_bytes!(concat!(
                    "../../fixtures/cad-snapshots/",
                    $variant,
                    "/references/face.json"
                )) as &[u8],
            ),
            (
                "section.brep",
                include_bytes!(concat!(
                    "../../fixtures/cad-snapshots/",
                    $variant,
                    "/section.brep"
                )) as &[u8],
            ),
            (
                "section.json",
                include_bytes!(concat!(
                    "../../fixtures/cad-snapshots/",
                    $variant,
                    "/section.json"
                )) as &[u8],
            ),
            (
                "section.svg",
                include_bytes!(concat!(
                    "../../fixtures/cad-snapshots/",
                    $variant,
                    "/section.svg"
                )) as &[u8],
            ),
        ]
    };
}

const V1: &[(&str, &[u8])] = snapshot_files!("a-countersink");
const V2: &[(&str, &[u8])] = snapshot_files!("b-counterbore");
const SOURCE_FILES: &[(&str, &[u8])] = &[
    (
        "__init__.py",
        include_bytes!("../../fixtures/cad-snapshots/source/__init__.py"),
    ),
    (
        "__main__.py",
        include_bytes!("../../fixtures/cad-snapshots/source/__main__.py"),
    ),
    (
        "generate.py",
        include_bytes!("../../fixtures/cad-snapshots/source/generate.py"),
    ),
    (
        "inventory.json",
        include_bytes!("../../fixtures/cad-snapshots/source/inventory.json"),
    ),
    (
        "mesh.py",
        include_bytes!("../../fixtures/cad-snapshots/source/mesh.py"),
    ),
    (
        "model.py",
        include_bytes!("../../fixtures/cad-snapshots/source/model.py"),
    ),
    (
        "requirements.txt",
        include_bytes!("../../fixtures/cad-snapshots/source/requirements.txt"),
    ),
    (
        "snapshot.py",
        include_bytes!("../../fixtures/cad-snapshots/source/snapshot.py"),
    ),
];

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
                    Replay a pinned CAD snapshot bundle over HTTP; no CAD execution.\n\
                    v1 is A (no base); v2 is B (requires an API base preview for A).\n\
                    --wait-stdin prints READY,\n\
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
    let files = match variant.as_str() {
        "v1" => V1,
        "v2" => V2,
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
    for (name, bytes) in files {
        let path = workspace.join(name);
        fs::create_dir_all(path.parent().ok_or("missing artifact parent")?)?;
        fs::write(path, bytes)?;
    }
    for (name, bytes) in SOURCE_FILES {
        let path = workspace.join("source").join(name);
        fs::create_dir_all(path.parent().ok_or("missing source parent")?)?;
        fs::write(path, bytes)?;
    }
    if wait_stdin {
        println!("READY");
        io::stdout().flush()?;
        if io::stdin().read_line(&mut String::new())? == 0 {
            return Err("stdin closed before release; no preview submitted".into());
        }
    }
    let mut artifacts = serde_json::Map::new();
    for (name, _) in files.iter().filter(|(name, _)| *name != "manifest.json") {
        artifacts.insert(
            (*name).to_owned(),
            json!(STANDARD.encode(fs::read(workspace.join(name))?)),
        );
    }
    let mut source_files = serde_json::Map::new();
    for (name, _) in SOURCE_FILES {
        source_files.insert(
            (*name).to_owned(),
            json!(STANDARD.encode(fs::read(workspace.join("source").join(name))?)),
        );
    }
    let response = client
        .post(format!("{api}/v1/attempts/{attempt_id}/previews"))
        .json(&json!({
            "input_revision": revision,
            "snapshot": {
                "manifest_base64": STANDARD.encode(fs::read(workspace.join("manifest.json"))?),
                "artifacts": artifacts,
                "source_files": source_files
            }
        }))
        .send()?;
    let status = response.status();
    let body: Value = response.json()?;
    println!("{}", json!({"status": status.as_u16(), "body": body}));
    Ok(status.is_success())
}
