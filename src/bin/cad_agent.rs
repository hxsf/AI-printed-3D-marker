//! Run a CAD attempt in the workspace allocated by marker-api.
#[path = "cad_agent/decision.rs"]
mod decision;
#[path = "cad_agent/replay.rs"]
mod replay;
#[path = "cad_agent/source.rs"]
mod source;
#[path = "cad_agent/source_loop.rs"]
mod source_loop;
#[path = "cad_agent/source_policy.rs"]
mod source_policy;
#[path = "cad_agent/worker_initial.rs"]
mod worker_initial;
use base64::{Engine, engine::general_purpose::STANDARD};
use marker_m1::contract::{
    ManualRecessGoal, ProgressStage, RECESS_COMMAND, RecessGoal, manual_recess_value,
};
use reqwest::blocking::{Client, Response};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    env,
    error::Error,
    fs,
    io::{self, Write},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    time::Duration,
};

type Result<T> = std::result::Result<T, Box<dyn Error>>;
const PLAN_SCHEMA: &str = "fan-seat-recess-depth/v1";
const MANUAL_PLAN_SCHEMA: &str = "manual-fan-seat-recess-depth/v1";

#[derive(Deserialize)]
struct Attempt {
    input_revision: i64,
    base_preview_id: Option<String>,
    goal: String,
    workspace_path: PathBuf,
    state: String,
    checkpoint: Option<Value>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Plan {
    schema: String,
    base_preview_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    annotation_id: Option<String>,
    depth_mm: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    cad_reference: Option<Value>,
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
            .send()?
            .error_for_status()?)
    }

    fn post(&self, path: &str, body: Value) -> Result<Response> {
        Ok(self
            .client
            .post(format!("{}{path}", self.url))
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
    let mut api_url = None;
    let mut api_socket = None;
    let mut workspace_override = None;
    let mut attempt_id = None;
    let mut python = "python3".to_owned();
    let mut pause_after = None;
    let mut initial_project_decision = None;
    let mut worker_initial_project = false;
    let mut worker_id = None;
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
            "--python" => python = args.next().ok_or("--python requires an interpreter")?,
            "--worker-initial-project" => worker_initial_project = true,
            "--worker-id" => {
                worker_id = Some(args.next().ok_or("--worker-id requires an ID")?);
            }
            "--initial-project-decision" => {
                initial_project_decision = Some(PathBuf::from(
                    args.next()
                        .ok_or("--initial-project-decision requires an executable")?,
                ));
            }
            "--pause-after" => {
                let stage = args
                    .next()
                    .ok_or("--pause-after requires planned, built or source-patch")?;
                if !matches!(stage.as_str(), "planned" | "built" | "source-patch") {
                    return Err("--pause-after requires planned, built or source-patch".into());
                }
                pause_after = Some(stage);
            }
            "--help" | "-h" => {
                println!(
                    "cad-agent --api URL --attempt ID [--api-socket PATH --workspace PATH] [--python PYTHON] [--initial-project-decision EXEC] [--pause-after planned|built|source-patch]\nSingle-worker initial project: --worker-initial-project --worker-id UUID --workspace PATH (no socket, decision executable or pause)"
                );
                return Ok(true);
            }
            _ => return Err(format!("unknown argument: {arg}").into()),
        }
    }

    if worker_initial_project {
        if api_socket.is_some() || initial_project_decision.is_some() || pause_after.is_some() {
            return Err("Worker initial projects cannot use managed execution options".into());
        }
        if worker_id.is_none() || workspace_override.is_none() {
            return Err("Worker initial projects require --worker-id and --workspace".into());
        }
    } else if worker_id.is_some() {
        return Err("--worker-id requires --worker-initial-project".into());
    }
    let mut client = Client::builder().timeout(Duration::from_secs(30));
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
    if worker_initial_project {
        return worker_initial::run(
            &api,
            &attempt_id,
            worker_id.as_deref().ok_or("Missing worker ID")?,
            workspace_override
                .as_deref()
                .ok_or("Missing worker workspace")?,
            &python,
        );
    }
    let attempt_path = format!("/v1/attempts/{attempt_id}");
    let attempt: Attempt = api.get(&attempt_path)?.json()?;
    if attempt.state != "running" {
        return Err("Attempt must be running".into());
    }
    let workspace = workspace_override.unwrap_or(attempt.workspace_path);
    use marker_m1::project_dialogue::{ProjectDialogue, accepted_project};
    if ProjectDialogue::read(&attempt.goal).is_some() {
        if attempt.base_preview_id.is_some() {
            return Err("Initial project dialogue must not have a base preview".into());
        }
        if let Some(root) = attempt
            .checkpoint
            .as_ref()
            .and_then(marker_m1::source_project::ManagedRoot::read)
        {
            return source::run_files(
                &api,
                &attempt_path,
                attempt.input_revision,
                &workspace,
                root.files(),
            );
        }
        let project = if let Some(checkpoint) = attempt.checkpoint.as_ref() {
            Some(accepted_project(checkpoint).ok_or("Invalid initial project checkpoint")?)
        } else {
            decision::initial_project(
                &api,
                &attempt_path,
                attempt.input_revision,
                &initial_project_decision.ok_or("Initial project decision is disabled")?,
            )?
        };
        return match project {
            Some(goal) => source::run_project(
                &api,
                &attempt_path,
                attempt.input_revision,
                &workspace,
                goal,
            ),
            None => Ok(true),
        };
    }
    if let Some(goal) = marker_m1::source_project::ProjectGoal::read(&attempt.goal) {
        if attempt.base_preview_id.is_some() {
            return Err("Initial source project must not have a base preview".into());
        }
        return source::run_project(
            &api,
            &attempt_path,
            attempt.input_revision,
            &workspace,
            goal,
        );
    }
    let base_id = attempt
        .base_preview_id
        .ok_or("A versioned CAD base is required")?;
    let base_path = format!("/v1/previews/{base_id}");
    let context = RunContext {
        api: &api,
        attempt_path: &attempt_path,
        base_id: &base_id,
        base_path: &base_path,
        revision: attempt.input_revision,
        workspace,
        python: &python,
        pause_after: pause_after.as_deref(),
    };
    if let Some(goal) = RecessGoal::scripted(&attempt.goal) {
        return replay::run(&context, goal, attempt.checkpoint);
    }
    if let Some(goal) = marker_m1::source_edit::SourceGoal::read(&attempt.goal) {
        return source::run(&context, goal, attempt.checkpoint);
    }
    run_fixed(&context, &attempt.goal, attempt.checkpoint)
}

struct RunContext<'a> {
    api: &'a Api,
    attempt_path: &'a str,
    base_id: &'a str,
    base_path: &'a str,
    revision: i64,
    workspace: PathBuf,
    python: &'a str,
    pause_after: Option<&'a str>,
}

fn run_fixed(context: &RunContext<'_>, goal: &str, checkpoint: Option<Value>) -> Result<bool> {
    let RunContext {
        api,
        attempt_path,
        base_id,
        revision,
        pause_after,
        ..
    } = context;
    let manual = ManualRecessGoal::read(goal);
    let (schema, depth, annotation_id, report_progress) = if let Some(goal) = manual {
        let depth =
            manual_recess_value(goal.depth_mm).ok_or("Invalid manual fan-seat parameter value")?;
        (MANUAL_PLAN_SCHEMA, depth, None, true)
    } else {
        let goal: RecessGoal = serde_json::from_str(goal)?;
        let depth = goal.depth_mm.ok_or("Missing fixed depth")?;
        if goal.command != RECESS_COMMAND
            || goal.annotation_id.is_empty()
            || !(depth > 0.0 && depth < 6.0)
        {
            return Err(
                "Expected set_recess_depth with an annotation ID and a depth between 0 and 6 mm"
                    .into(),
            );
        }
        (
            PLAN_SCHEMA,
            depth,
            Some(goal.annotation_id),
            goal.demo.is_some(),
        )
    };
    let (plan, plan_source) = match checkpoint {
        Some(saved) => {
            let plan: Plan = serde_json::from_value(saved)?;
            if plan.schema != schema
                || plan.base_preview_id != *base_id
                || plan.annotation_id != annotation_id
                || plan.cad_reference.is_some() != annotation_id.is_some()
                || plan.depth_mm != depth
            {
                return Err(
                    "Saved checkpoint does not match the attempt's deterministic command".into(),
                );
            }
            (plan, "api_checkpoint")
        }
        None => {
            let (cad_reference, source) = if let Some(id) = &annotation_id {
                (Some(resolve_annotation(context, id)?), "annotation")
            } else {
                (None, "manual_parameter")
            };
            let plan = Plan {
                schema: schema.into(),
                base_preview_id: (*base_id).to_owned(),
                annotation_id,
                depth_mm: depth,
                cad_reference,
            };
            api.post(
                &format!("{attempt_path}/checkpoint"),
                json!({
                    "input_revision": revision, "checkpoint": plan,
                }),
            )?
            .error_for_status()?;
            (plan, source)
        }
    };

    gate(*pause_after, "planned")?;
    let response = build_candidate(context, &plan, report_progress, None)?;
    Ok(report_preview(response, plan_source)?.is_some())
}

fn resolve_annotation(context: &RunContext<'_>, annotation_id: &str) -> Result<Value> {
    let RunContext {
        api,
        base_id,
        base_path,
        ..
    } = context;
    let annotations: Vec<Value> = api.get(&format!("{base_path}/annotations"))?.json()?;
    let annotation = annotations
        .iter()
        .find(|a| a["id"] == annotation_id)
        .ok_or("Annotation does not belong to the base preview")?;
    let reference = &annotation["reference"];
    if reference["preview_id"] != *base_id || reference["kind"] != "face" {
        return Err("Expected a face annotation in the selected base preview".into());
    }
    let resolved: Value = api
        .post(&format!("{base_path}/resolve"), reference.clone())?
        .error_for_status()?
        .json()?;
    if resolved["api_reference"] != *reference || !resolved["cad_reference"].is_object() {
        return Err("The native CAD resolution does not match the requested face".into());
    }
    Ok(resolved["cad_reference"].clone())
}

fn build_candidate(
    context: &RunContext<'_>,
    plan: &Plan,
    report_progress: bool,
    expected_manifest: Option<&str>,
) -> Result<Response> {
    let RunContext {
        api,
        attempt_path,
        base_path,
        revision,
        workspace,
        python,
        pause_after,
        ..
    } = context;
    fs::write(workspace.join("plan.json"), serde_json::to_vec(plan)?)?;
    let base_dir = workspace.join("base");
    download_base(api, base_path, &base_dir)?;
    if let Some(expected) = expected_manifest
        && format!(
            "{:x}",
            Sha256::digest(fs::read(base_dir.join("manifest.json"))?)
        ) != expected
    {
        return Err("Base manifest no longer matches the inspected snapshot".into());
    }
    let mut child = Command::new(python)
        .args([
            "-E",
            "-s",
            "-B",
            "-m",
            "cad_samples.edit_agent",
            "--workspace",
        ])
        .arg(workspace)
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()?;
    if report_progress {
        let progress = api
            .post(
                &format!("{attempt_path}/events"),
                json!({
                    "input_revision": revision,
                    "stage": ProgressStage::CadBuild,
                    "message": "CAD 内核正在构建候选",
                }),
            )
            .and_then(|response| Ok(response.error_for_status()?));
        if let Err(error) = progress {
            let _ = child.kill();
            let _ = child.wait();
            return Err(error);
        }
    }
    let worker = child.wait_with_output()?;
    if !worker.status.success() {
        return Err(String::from_utf8_lossy(&worker.stderr).into_owned().into());
    }
    gate(*pause_after, "built")?;

    let output = workspace.join("candidate");
    let candidate = output.join("b-counterbore");
    let source = output.join("source");
    let manifest = fs::read(candidate.join("manifest.json"))?;
    let parsed: Value = serde_json::from_slice(&manifest)?;
    let inventory = fs::read(source.join("inventory.json"))?;
    let parsed_inventory: Value = serde_json::from_slice(&inventory)?;
    let artifacts = encode_files(&candidate, &parsed["artifacts"])?;
    let mut source_files = encode_files(&source, &parsed_inventory)?;
    source_files.insert("inventory.json".to_owned(), STANDARD.encode(inventory));
    api.post(
        &format!("{attempt_path}/previews"),
        json!({
            "input_revision": revision,
            "complete": expected_manifest.is_none(),
            "snapshot": {
                "manifest_base64": STANDARD.encode(manifest),
                "artifacts": artifacts,
                "source_files": source_files,
            },
        }),
    )
}

fn report_preview(response: Response, plan_source: &str) -> Result<Option<Value>> {
    let status = response.status();
    let body: Value = response.json()?;
    println!(
        "{}",
        json!({"status":status.as_u16(),"body":body,"plan_source":plan_source})
    );
    Ok(status.is_success().then_some(body))
}

fn gate(pause: Option<&str>, stage: &str) -> Result<()> {
    if pause == Some(stage) {
        println!("READY {stage}");
        io::stdout().flush()?;
        if io::stdin().read_line(&mut String::new())? == 0 {
            return Err("stdin closed before the Agent was released".into());
        }
    }
    Ok(())
}

fn download_base(api: &Api, preview_path: &str, directory: &Path) -> Result<()> {
    let preview: Value = api.get(preview_path)?.json()?;
    let artifacts = preview["snapshot"]["artifacts"]
        .as_array()
        .ok_or("Base preview has no bound CAD archive")?;
    fs::create_dir(directory)?;
    for artifact in artifacts {
        let name = artifact["name"].as_str().ok_or("Missing artifact name")?;
        if name.starts_with("source/") {
            continue;
        }
        let path = archive_path(directory, name)?;
        let bytes = api
            .get(&format!("{preview_path}/artifacts/{name}"))?
            .bytes()?;
        if artifact["byte_length"].as_u64() != Some(bytes.len() as u64)
            || artifact["sha256"] != format!("{:x}", Sha256::digest(&bytes))
        {
            return Err(format!("Archived artifact digest or length mismatch: {name}").into());
        }
        fs::create_dir_all(path.parent().ok_or("Missing artifact parent")?)?;
        fs::write(path, bytes)?;
    }
    Ok(())
}

fn encode_files(root: &Path, inventory: &Value) -> Result<BTreeMap<String, String>> {
    inventory
        .as_object()
        .ok_or("Missing file inventory")?
        .keys()
        .map(|name| {
            Ok((
                name.clone(),
                STANDARD.encode(fs::read(archive_path(root, name)?)?),
            ))
        })
        .collect()
}

fn archive_path(root: &Path, name: &str) -> Result<PathBuf> {
    if name
        .split('/')
        .any(|part| part.is_empty() || matches!(part, "." | ".."))
        || !name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_.-/".contains(&b))
    {
        return Err("Expected a safe relative artifact name".into());
    }
    Ok(root.join(name))
}
