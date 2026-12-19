//! Socketless Worker execution of an API-frozen, installed square-washer recipe.
//! No task-provided source, path, executable or decision program is evaluated.
use super::{Api, Result, report_preview};
use marker_m1::{project_dialogue::ProjectDialogue, source_project::ProjectGoal};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    fs,
    io::{Read, Write},
    path::Path,
    process::{Command, Stdio},
};
use uuid::Uuid;

const SNAPSHOT_LIMIT: u64 = 12 * 1024 * 1024;
// Import only the installed exporter. The only script argument is the fresh
// Worker-owned scratch directory; JSON stdin is generated below, not forwarded.
const RUNNER: &str = r#"import json, sys
from pathlib import Path
# Worker sets cwd to the trusted producer installation, never the job scratch.
sys.path.insert(0, str(Path.cwd()))
from cad_samples.source_runner.__main__ import build
json.dump(build(Path(sys.argv[1]), json.load(sys.stdin)), sys.stdout, allow_nan=False)
"#;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Envelope {
    job: Job,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Job {
    id: String,
    attempt_id: String,
    session_id: String,
    input_revision: i64,
    base_preview_id: Value,
    goal: String,
    state: String,
    worker_id: String,
    attempt_state: String,
    kind: String,
    model_uid: String,
    frozen_project: Value,
    parameter_diff_base: Option<Value>,
}

fn canonical_uuid(value: &str) -> Result<()> {
    if Uuid::parse_str(value)?.to_string() != value {
        return Err("Expected a canonical UUID".into());
    }
    Ok(())
}

fn validated_project(job: &Job, attempt: &Value, aid: &str, worker: &str) -> Result<ProjectGoal> {
    for id in [
        aid,
        worker,
        &job.id,
        &job.attempt_id,
        &job.session_id,
        &job.model_uid,
        &job.worker_id,
    ] {
        canonical_uuid(id)?;
    }
    let editing = job.kind == "washer_hole";
    if job.id != aid
        || job.attempt_id != aid
        || job.worker_id != worker
        || (!editing && job.kind != "initial_square_washer")
        || job.state != "claimed"
        || job.attempt_state != "running"
        || job.input_revision <= 0
        || editing != job.base_preview_id.is_string()
        || attempt["id"] != aid
        || attempt["session_id"] != job.session_id
        || attempt["model_uid"] != job.model_uid
        || attempt["input_revision"] != job.input_revision
        || attempt["goal"] != job.goal
        || attempt.get("base_preview_id") != Some(&job.base_preview_id)
        || attempt["state"] != "running"
    {
        return Err("Frozen Worker initial project does not match the claimed attempt".into());
    }
    if editing {
        let parent = job.parameter_diff_base.as_ref().ok_or("No frozen parent")?;
        if parent["identity"]["model_uid"] != job.model_uid
            || parent["identity"]["part_id"] != "square-washer"
        {
            return Err("Different parent".into());
        }
        let project = ProjectGoal::read_frozen_parent(job.frozen_project.clone())
            .ok_or("Missing fixed recipe")?;
        project.validate().map_err(|e| e.message)?;
        let goal =
            marker_m1::source_edit::SourceGoal::read(&job.goal).ok_or("Missing typed patch")?;
        return project
            .patched_parameter(&goal)
            .map_err(|e| e.message.into());
    }
    if job.parameter_diff_base.is_some() {
        return Err("Unexpected parent".into());
    }
    if ProjectDialogue::read(&job.goal).is_none() {
        return Err("Worker initial project requires the accepted message dialogue".into());
    }
    let dialogue: Value = serde_json::from_str(&job.goal)?;
    if dialogue.as_object().is_none_or(|fields| fields.len() != 3)
        || dialogue["message_id"].as_i64().is_none_or(|id| id <= 0)
    {
        return Err("Initial project message identity is invalid".into());
    }
    if let Some(prior) = dialogue["clarification_of"].as_str() {
        canonical_uuid(prior)?;
    }
    let checkpoint = attempt["checkpoint"]
        .as_object()
        .ok_or("Missing accepted project")?;
    if checkpoint.len() != 2
        || checkpoint.get("schema").and_then(Value::as_str) != Some("initial-source-project/v1")
        || checkpoint.get("project") != Some(&job.frozen_project)
    {
        return Err("Frozen project differs from the attempt checkpoint".into());
    }
    let project = ProjectGoal::read(&job.frozen_project.to_string())
        .ok_or("Expected only the fixed square-washer dimensions")?;
    project.validate().map_err(|error| error.message)?;
    Ok(project)
}

fn runner_input(job: &Job, project: &ProjectGoal) -> Value {
    if let Some(parent) = &job.parameter_diff_base {
        return json!({"base_identity":parent["identity"],"parameter_diff_base":parent,"files":project.files()});
    }
    json!({
        "root_identity": {"model_uid": job.model_uid, "part_id": "square-washer", "version": "v1"},
        "files": project.files(),
    })
}

pub(super) fn run(
    api: &Api,
    aid: &str,
    worker: &str,
    workspace: &Path,
    python: &str,
) -> Result<bool> {
    canonical_uuid(aid)?;
    canonical_uuid(worker)?;
    let origin = reqwest::Url::parse(&api.url)?;
    if !matches!(origin.scheme(), "http" | "https")
        || origin.host_str().is_none()
        || !origin.username().is_empty()
        || origin.password().is_some()
        || origin.path() != "/"
        || origin.query().is_some()
        || origin.fragment().is_some()
    {
        return Err("Worker API must be an HTTP origin without credentials or path".into());
    }
    let envelope: Envelope = api
        .get(&format!("/v1/worker/jobs/{aid}?worker_id={worker}"))?
        .json()?;
    let attempt_path = format!("/v1/attempts/{aid}");
    let attempt: Value = api.get(&attempt_path)?.json()?;
    let project = validated_project(&envelope.job, &attempt, aid, worker)?;
    if fs::symlink_metadata(workspace)?.file_type().is_symlink()
        || !workspace.is_dir()
        || fs::read_dir(workspace)?.next().is_some()
    {
        return Err("Worker initial project needs a fresh empty scratch directory".into());
    }
    let input = serde_json::to_vec(&runner_input(&envelope.job, &project))?;
    let mut child = Command::new(python)
        .args(["-I", "-B", "-c", RUNNER])
        .arg(workspace)
        .env_clear()
        .env("PATH", "/usr/local/bin:/usr/bin:/bin")
        .env("HOME", "/tmp")
        .env("XDG_CACHE_HOME", workspace.join("cache"))
        .env("OMP_NUM_THREADS", "1")
        .env("OPENBLAS_NUM_THREADS", "1")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()?;
    let result = (|| -> Result<Vec<u8>> {
        child
            .stdin
            .take()
            .ok_or("Missing CAD stdin")?
            .write_all(&input)?;
        let progress = if envelope.job.kind == "washer_hole" {
            "CAD 内核正在按选定版本重建方垫片并计算几何差异"
        } else {
            "CAD 内核正在构建已确认尺寸的方垫片首件"
        };
        api.post(
            &format!("{attempt_path}/events"),
            json!({
                "input_revision": envelope.job.input_revision, "stage": "cad_build",
                "message": progress,
            }),
        )?
        .error_for_status()?;
        let mut bytes = Vec::new();
        child
            .stdout
            .take()
            .ok_or("Missing CAD stdout")?
            .take(SNAPSHOT_LIMIT + 1)
            .read_to_end(&mut bytes)?;
        if bytes.len() as u64 > SNAPSHOT_LIMIT {
            return Err("Initial CAD snapshot exceeded the upload limit".into());
        }
        if !child.wait()?.success() {
            return Err("Fixed initial CAD build failed".into());
        }
        Ok(bytes)
    })();
    if result.is_err() {
        let _ = child.kill();
        let _ = child.wait();
    }
    let snapshot: Value = serde_json::from_slice(&result?)?;
    let response = api.client.post(format!("{}{attempt_path}/previews", api.url))
        .header("x-marker-worker-id", worker)
        .json(&json!({"input_revision": envelope.job.input_revision, "complete": true, "snapshot": snapshot}))
        .send()?;
    Ok(report_preview(response, "worker_frozen_initial_project")?.is_some())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture() -> (Job, Value) {
        let aid = Uuid::new_v4().to_string();
        let goal = json!({"command":"plan_initial_source_project", "message_id":1, "clarification_of":null}).to_string();
        let frozen_project = json!({"command":"create_cad_source_project", "side_mm":40,
                                   "hole_diameter_mm":4.8,"thickness_mm":4});
        let job: Job = serde_json::from_value(json!({
            "id":aid,"attempt_id":aid,"session_id":Uuid::new_v4().to_string(),"input_revision":2,
            "base_preview_id":null,"goal":goal,"state":"claimed","worker_id":Uuid::new_v4().to_string(),
            "attempt_state":"running","kind":"initial_square_washer","model_uid":Uuid::new_v4().to_string(),
            "frozen_project":frozen_project,
        })).unwrap();
        let attempt = json!({"id":job.id,"session_id":job.session_id,"model_uid":job.model_uid,
            "input_revision":job.input_revision,"base_preview_id":null,"goal":job.goal,"state":"running",
            "checkpoint":{"schema":"initial-source-project/v1","project":job.frozen_project}});
        (job, attempt)
    }

    #[test]
    fn frozen_project_produces_only_the_installed_three_files() {
        let (job, attempt) = fixture();
        let project = validated_project(&job, &attempt, &job.id, &job.worker_id).unwrap();
        let input = runner_input(&job, &project);
        assert_eq!(input.as_object().unwrap().len(), 2);
        assert_eq!(
            input["root_identity"],
            json!({"model_uid":job.model_uid,"part_id":"square-washer","version":"v1"})
        );
        assert_eq!(input["files"].as_object().unwrap().len(), 3);
        assert_eq!(
            input["files"]["dimensions.py"],
            "SIDE_MM = 40\nHOLE_DIAMETER_MM = 4.8\nTHICKNESS_MM = 4\n"
        );
        assert_eq!(
            input["files"],
            serde_json::to_value(project.files()).unwrap()
        );
    }

    #[test]
    fn changed_claim_or_attempt_binding_is_rejected() {
        let (job, attempt) = fixture();
        for (key, value) in [
            ("id", json!(Uuid::new_v4().to_string())),
            ("model_uid", json!(Uuid::new_v4().to_string())),
            ("input_revision", json!(3)),
            ("base_preview_id", json!(Uuid::new_v4().to_string())),
            ("goal", json!("{}")),
            ("state", json!("completed")),
        ] {
            let mut changed = attempt.clone();
            changed[key] = value;
            assert!(
                validated_project(&job, &changed, &job.id, &job.worker_id).is_err(),
                "{key}"
            );
        }
        let mut changed = attempt.clone();
        changed["checkpoint"]["project"]["hole_diameter_mm"] = json!(8);
        assert!(validated_project(&job, &changed, &job.id, &job.worker_id).is_err());
        assert!(validated_project(&job, &attempt, &job.id, &Uuid::new_v4().to_string()).is_err());
    }

    #[test]
    fn arbitrary_source_and_non_fixed_dimensions_are_rejected() {
        for extra in [
            json!({"files":{"model.py":"arbitrary"}}),
            json!({"diameter_only":true}),
            json!({"side_mm":201}),
            json!({"hole_diameter_mm":4.001}),
            json!({"command":"other"}),
        ] {
            let (mut job, mut attempt) = fixture();
            job.frozen_project
                .as_object_mut()
                .unwrap()
                .extend(extra.as_object().unwrap().clone());
            attempt["checkpoint"]["project"] = job.frozen_project.clone();
            assert!(validated_project(&job, &attempt, &job.id, &job.worker_id).is_err());
        }
    }
}
