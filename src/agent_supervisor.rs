//! Shared admission, cancellation and archive ownership across managed runtimes.
mod project;
use crate::project_runtime::Scope;
use crate::{
    api::agent_socket_router,
    cad_review::CadWorker,
    contract::{
        CorrectParameterEdit, FinishAttempt, Outcome, ParameterSubmission, ResumeAttempt,
        SnapshotInput, StartParameterEdit,
    },
    operation_trace::{self, StageClock},
    source_edit::{BuildSource, is_source_goal},
    store::{Error, Result, Store},
};
use project::Runtime;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeSet, HashMap},
    fs::{self, File, OpenOptions},
    future::Future,
    os::unix::fs::{FileTypeExt, MetadataExt, PermissionsExt},
    path::{Path, PathBuf},
    process::Stdio,
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::UnixListener,
    process::Command,
    sync::{Mutex, Notify, mpsc, oneshot, watch},
    task::JoinHandle,
    time::{interval, timeout},
};

const DOCKER_TIMEOUT: Duration = Duration::from_secs(30);
const DOCKER_LAUNCH_TIMEOUT: Duration = Duration::from_secs(120);
const OWNER_LABEL: &str = "io.marker.api-owner";
const CONTAINER_SOCKET: &str = "/run/marker-agent.sock";

#[derive(Default)]
pub struct SourceAgentOptions {
    pub image: Option<String>,
}

struct OwnedContainer {
    id: String,
    session_id: Option<String>,
    attempt_id: Option<String>,
}

fn container_ids(output: &str) -> Result<Vec<String>> {
    output
        .lines()
        .filter(|line| !line.is_empty())
        .map(|id| {
            if id.len() != 64 || !id.bytes().all(|byte| byte.is_ascii_hexdigit()) {
                return Err(cleanup_pending("Docker did not return full container IDs"));
            }
            Ok(id.to_owned())
        })
        .collect()
}

fn inspected_owned_container(
    id: &str,
    owner: &str,
    inspected: &Value,
) -> Result<Option<OwnedContainer>> {
    if inspected["Id"].as_str() != Some(id) || !inspected["Config"].is_object() {
        return Err(cleanup_pending(
            "Docker container inspection was incomplete",
        ));
    }
    let labels = inspected["Config"]
        .get("Labels")
        .ok_or_else(|| cleanup_pending("Docker container inspection omitted labels"))?;
    if labels.is_null() {
        return Ok(None);
    }
    let labels = labels
        .as_object()
        .ok_or_else(|| cleanup_pending("Docker container labels were invalid"))?;
    if labels.get(OWNER_LABEL).and_then(Value::as_str) != Some(owner) {
        return Ok(None);
    }
    let identity = |key| {
        labels
            .get(key)
            .and_then(Value::as_str)
            .filter(|value| uuid::Uuid::parse_str(value).is_ok())
            .map(str::to_owned)
    };
    Ok(Some(OwnedContainer {
        id: id.to_owned(),
        session_id: identity("io.marker.session"),
        attempt_id: identity("io.marker.attempt"),
    }))
}

fn interrupted_attempt(store: &Store, container: &OwnedContainer) -> Result<Option<(String, i64)>> {
    let (Some(sid), Some(aid)) = (&container.session_id, &container.attempt_id) else {
        return Ok(None);
    };
    let attempt = match store.attempt(aid) {
        Ok(attempt) => attempt,
        Err(error) if error.status == 404 => return Ok(None),
        Err(error) => return Err(error),
    };
    if attempt["session_id"].as_str() != Some(sid) || attempt["state"] != "running" {
        return Ok(None);
    }
    let session = store.session(sid)?;
    let Some(revision) = attempt["input_revision"].as_i64() else {
        return Err(Error::internal("Stored attempt revision is missing"));
    };
    if session["state"] != "running"
        || session["current_attempt_id"].as_str() != Some(aid)
        || session["input_revision"].as_i64() != Some(revision)
    {
        return Ok(None);
    }
    Ok(Some((aid.clone(), revision)))
}

fn settle_interrupted_attempts(store: &Store, containers: &[OwnedContainer]) -> Result<usize> {
    let mut attempts = BTreeSet::new();
    for container in containers {
        if let Some(attempt) = interrupted_attempt(store, container)? {
            attempts.insert(attempt);
        }
    }
    for (id, input_revision) in &attempts {
        // Commit the write fence before deleting its container evidence. A
        // second crash can then retry cleanup without losing the interruption.
        // Do not use fail_target: startup must propagate persistence failures.
        store.finish(
            id,
            FinishAttempt {
                input_revision: *input_revision,
                outcome: Outcome::Failed,
            },
        )?;
    }
    Ok(attempts.len())
}

fn confirm_cid_removed(output: &str) -> Result<()> {
    if !container_ids(output)?.is_empty() {
        return Err(cleanup_pending("Owned container could not be removed"));
    }
    Ok(())
}

fn cancelled_build() -> Error {
    Error::new(409, "stale_attempt", "This Agent's CAD build was cancelled")
}

fn cleanup_pending(message: impl Into<String>) -> Error {
    Error::new(503, "agent_cleanup_pending", message)
}

fn copy_error(error: &Error) -> Error {
    Error::new(error.status, error.code, &error.message)
}

async fn cancelled(cancel: &mut watch::Receiver<bool>) {
    loop {
        // Cancellation is a level, including when close precedes subscribe.
        if *cancel.borrow_and_update() {
            return;
        }
        if cancel.changed().await.is_err() {
            return;
        }
    }
}

struct CadRunnerObservation {
    draft_error: Option<crate::provider::source::DraftError>,
    status: &'static str,
    container_id: Option<String>,
    elapsed_ms: Option<u64>,
}

impl Default for CadRunnerObservation {
    fn default() -> Self {
        Self {
            draft_error: None,
            status: "not_started",
            container_id: None,
            elapsed_ms: None,
        }
    }
}

impl CadRunnerObservation {
    fn decode(&mut self, bytes: &[u8]) -> Result<SnapshotInput> {
        // Export limits are not source errors. Replaying the same geometry
        // cannot fix them, and no automatic change of tolerances is allowed.
        if let Some(error) = crate::snapshot::budget::runner_error(bytes) {
            return Err(error);
        }
        if bytes.len() <= 128
            && let Ok(fault) = serde_json::from_slice(bytes)
        {
            self.draft_error = Some(fault);
            return Err(Error::new(
                422,
                "source_build_failed",
                "FreeCAD draft failed during authoring",
            ));
        }
        serde_json::from_slice(bytes).map_err(|_| {
            Error::new(
                422,
                "source_build_failed",
                "CAD runner output was not a snapshot",
            )
        })
    }

    fn value(&self) -> Value {
        json!({"status":self.status,"container_id":self.container_id,"elapsed_ms":self.elapsed_ms})
    }

    fn returned(&mut self, result: &Result<SnapshotInput>) {
        self.status = match result {
            Ok(_) => "exited_success",
            Err(error) if error.code == "stale_attempt" => "cancelled",
            Err(error) if error.code == "source_build_timeout" => "timeout",
            Err(_) if self.status == "not_started" => "not_started",
            Err(_) => "failed",
        };
    }
}

struct CadBuildTrace {
    clock: StageClock,
    tool_call_id: Option<String>,
}

impl CadBuildTrace {
    fn record(
        &self,
        phase: &str,
        runner: &CadRunnerObservation,
        cleanup: Option<bool>,
        error: Option<&Error>,
        preview: Option<&Value>,
    ) -> Value {
        let outcome = match error {
            Some(error) if error.code == "stale_attempt" => "cancelled",
            Some(_) => "failed",
            None if phase == "requested" => "running",
            None => "succeeded",
        };
        json!({
            "build_id":self.clock.id(),"tool_call_id":self.tool_call_id,"phase":phase,
            "started_unix_ms":self.clock.started_unix_ms(),
            "elapsed_ms":if phase == "requested" {None} else {Some(self.clock.elapsed_ms())},
            "runner":runner.value(),"cleanup_confirmed":cleanup,"outcome":outcome,
            "error_code":error.map(|error| error.code),
            "preview_id":preview.and_then(|value| value["id"].as_str()),
            "source_commit_id":preview.and_then(|value| value["source_commit_id"].as_str()),
        })
    }
}

async fn record_cad_trace(store: Arc<Store>, aid: &str, revision: i64, record: Value) {
    let aid = aid.to_owned();
    if crate::api::run(store, move |store| {
        operation_trace::record_cad(store, &aid, revision, record)
    })
    .await
    .is_err()
    {
        // Telemetry cannot alter the build result or release its cleanup fence.
        eprintln!("CAD operation trace unavailable");
    }
}

struct BuildHandle {
    name: String,
    task: JoinHandle<Result<()>>,
}

#[derive(Default)]
struct BuildState {
    closed: bool,
    jobs: Vec<BuildHandle>,
    cleanup_error: Option<Error>,
}

/// One actual Agent invocation, never the session's changing desired target.
struct AttemptBuilds {
    project: Option<Scope>,
    session_id: String,
    attempt_id: String,
    cancel: watch::Sender<bool>,
    state: Mutex<BuildState>,
    // Single-use, in memory on the API side. Never sent to the coordinator or runner.
    review: Mutex<Option<crate::provider::source::ReviewGrant>>,
}

impl AttemptBuilds {
    fn new(session_id: &str, attempt_id: &str) -> Self {
        let (cancel, _) = watch::channel(false);
        Self {
            project: None,
            session_id: session_id.into(),
            attempt_id: attempt_id.into(),
            cancel,
            state: Mutex::new(BuildState::default()),
            review: Mutex::new(None),
        }
    }

    // Both source and document refinements can fail after a successful
    // build. The old draft is private to this attempt. Only publish it
    // after confirmed cleanup, under the same cancellation and DB fences.
    async fn retain_on_error(
        &self,
        store: Arc<Store>,
        review: Option<crate::provider::source::ReviewGrant>,
        failure: Error,
        cleanup: Result<()>,
    ) -> (Result<Value>, Result<()>) {
        if failure.code == "snapshot_limit" && cleanup.is_ok() && !*self.cancel.borrow() {
            // A failed coordinator RPC is private. Show the bounded diagnostic
            // on the exact live attempt, including imports without a model.
            let id = self.attempt_id.clone();
            let message = failure.message.clone();
            let _ = crate::api::run(store.clone(), move |s| {
                let mut db = s.connection()?;
                let tx = db.transaction()?;
                let rev = crate::store::attempt(&tx, &id)?["input_revision"]
                    .as_i64()
                    .ok_or_else(Error::missing)?;
                let row = crate::store::fence(&tx, &id, rev, true)?;
                crate::store::event(
                    &tx,
                    row["session_id"].as_str().ok_or_else(Error::missing)?,
                    &id,
                    None,
                    "progress",
                    json!({"input_revision":rev,"message":message}),
                )?;
                tx.commit()?;
                Ok(())
            })
            .await;
        }
        let Some(model) = review.filter(|r| r.has_draft()) else {
            return (Err(failure), cleanup);
        };
        if cleanup.is_err() || *self.cancel.borrow() {
            return (Err(failure), cleanup);
        }
        let cancelled = self.cancel.subscribe();
        let result = crate::api::run(store, move |s| {
            if *cancelled.borrow() {
                return Err(cancelled_build());
            }
            model.retain(s, failure, None)
        })
        .await;
        (result, cleanup)
    }

    async fn register<F>(&self, name: String, work: F) -> Result<oneshot::Receiver<Result<Value>>>
    where
        F: Future<Output = (Result<Value>, Result<()>)> + Send + 'static,
    {
        let mut state = self.state.lock().await;
        if state.closed {
            return Err(cancelled_build());
        }
        let (response, receiver) = oneshot::channel();
        // No await between spawn and registration. Closing takes this same lock.
        let task = tokio::spawn(async move {
            let (result, cleanup) = work.await;
            let result = match &cleanup {
                Ok(()) => result,
                Err(error) => Err(copy_error(error)),
            };
            let _ = response.send(result);
            cleanup
        });
        state.jobs.push(BuildHandle { name, task });
        Ok(receiver)
    }

    async fn close(&self) {
        let mut state = self.state.lock().await;
        state.closed = true;
        self.cancel.send_replace(true);
    }

    // Called once by this attempt's supervisor, after close. Completed handles
    // stay registered until here, so an earlier cleanup failure cannot be lost.
    async fn drain(&self, docker: Option<&Docker>) -> Result<()> {
        let jobs = {
            let mut state = self.state.lock().await;
            debug_assert!(state.closed);
            std::mem::take(&mut state.jobs)
        };
        let mut failure = None;
        for job in jobs {
            let result = match job.task.await {
                Ok(result) => result,
                Err(error) => {
                    // A panic is not proof of cleanup, even if removal succeeds.
                    if let Some(docker) = docker {
                        let _ = docker.remove(&job.name).await;
                    }
                    Err(cleanup_pending(format!(
                        "CAD cleanup task did not finish for {}: {error}",
                        job.name
                    )))
                }
            };
            if let Err(error) = result {
                eprintln!("CAD container {} cleanup: {}", job.name, error.message);
                failure.get_or_insert(error);
            }
        }
        let mut state = self.state.lock().await;
        if state.cleanup_error.is_none() {
            state.cleanup_error = failure;
        }
        match &state.cleanup_error {
            Some(error) => Err(copy_error(error)),
            None => Ok(()),
        }
    }
}

#[derive(Clone)]
pub(crate) struct SourceRunner {
    supervisor: Arc<AgentSupervisor>,
    builds: Arc<AttemptBuilds>,
}

impl SourceRunner {
    pub(crate) async fn build(&self, id: String, input: BuildSource) -> Result<Value> {
        if id != self.builds.attempt_id {
            return Err(cancelled_build());
        }
        self.supervisor
            .clone()
            .build_source(self.builds.clone(), id, input)
            .await
    }
}

struct Docker {
    host: String,
    daemon_id: String,
    image: String,
    source_agent_image: Option<String>,
    bundled_agent: bool,
    owner: String,
    user: Option<String>,
}

impl Docker {
    fn command(&self, args: &[&str]) -> Command {
        let mut command = Command::new("docker");
        for name in [
            "DOCKER_HOST",
            "DOCKER_CONTEXT",
            "DOCKER_TLS",
            "DOCKER_TLS_VERIFY",
            "DOCKER_CERT_PATH",
        ] {
            command.env_remove(name);
        }
        command
            .arg("--host")
            .arg(&self.host)
            .args(args)
            .kill_on_drop(true);
        command
    }

    async fn call(&self, args: &[&str]) -> Result<String> {
        self.bounded(DOCKER_TIMEOUT, args).await
    }

    async fn bounded(&self, duration: Duration, args: &[&str]) -> Result<String> {
        timeout(duration, self.output(args))
            .await
            .map_err(|_| Error::new(503, "docker_timeout", "Docker command timed out"))?
    }

    async fn output(&self, args: &[&str]) -> Result<String> {
        let output = self.command(args).output().await.map_err(|error| {
            eprintln!("Docker CLI: {error}");
            Error::new(503, "docker_unavailable", "Could not run Docker")
        })?;
        if !output.status.success() {
            eprintln!(
                "Docker {}: {}",
                args[0],
                String::from_utf8_lossy(&output.stderr).trim()
            );
            return Err(Error::new(
                503,
                "docker_unavailable",
                "Docker command failed",
            ));
        }
        Ok(String::from_utf8_lossy(&output.stdout).trim().to_owned())
    }

    async fn remove(&self, name: &str) -> Result<()> {
        if self.call(&["rm", "--force", name]).await.is_ok() {
            return Ok(());
        }
        let filter = format!("name=^/{name}$");
        if self
            .call(&["container", "ls", "--all", "--quiet", "--filter", &filter])
            .await?
            .is_empty()
        {
            return Ok(());
        }
        Err(Error::new(
            503,
            "agent_cleanup_pending",
            "Old Agent container could not be removed",
        ))
    }

    async fn remove_id(&self, id: &str) -> Result<()> {
        // CID cleanup must not use remove(name)'s name-based absence fallback.
        let _ = self.call(&["rm", "--force", id]).await;
        let filter = format!("id={id}");
        let remaining = self
            .call(&[
                "container",
                "ls",
                "--all",
                "--quiet",
                "--no-trunc",
                "--filter",
                &filter,
            ])
            .await?;
        confirm_cid_removed(&remaining)
    }

    async fn recover_interrupted(&self, store: &Store) -> Result<Vec<OwnedContainer>> {
        let owner_filter = format!("label={}", self.owner);
        let listed = self
            .call(&[
                "container",
                "ls",
                "--all",
                "--quiet",
                "--no-trunc",
                "--filter",
                &owner_filter,
            ])
            .await?;
        let owner = self
            .owner
            .strip_prefix(&format!("{OWNER_LABEL}="))
            .ok_or_else(|| Error::internal("Managed Docker owner is invalid"))?;
        let mut containers = Vec::new();
        for id in container_ids(&listed)? {
            let inspected = self
                .call(&[
                    "container",
                    "inspect",
                    "--format",
                    r#"{"Id":{{json .Id}},"Config":{"Labels":{{json .Config.Labels}}}}"#,
                    &id,
                ])
                .await?;
            let inspected: Value = serde_json::from_str(&inspected)
                .map_err(|_| cleanup_pending("Could not parse Docker container inspection"))?;
            if let Some(container) = inspected_owned_container(&id, owner, &inspected)? {
                containers.push(container);
            }
        }
        let interrupted = settle_interrupted_attempts(store, &containers)?;
        // Cleanup eligibility is broader than settlement: failed/completed/stale
        // owned containers still need removal, including after a second crash.
        for container in &containers {
            self.remove_id(&container.id).await?;
        }
        if !containers.is_empty() {
            eprintln!(
                "Startup cleaned {} owned containers; settled {interrupted} interrupted attempts as failed",
                containers.len()
            );
        }
        Ok(containers)
    }

    async fn seal_stopped_agent(
        &self,
        store: &Store,
        attempt: &Value,
        name: &str,
    ) -> Result<String> {
        if self.call(&["info", "--format", "{{.ID}}"]).await? != self.daemon_id {
            return Err(cleanup_pending("Docker daemon changed during stop cleanup"));
        }
        let inspected = self
            .call(&[
                "container",
                "inspect",
                "--format",
                r#"{"Id":{{json .Id}},"Config":{"Labels":{{json .Config.Labels}}}}"#,
                name,
            ])
            .await?;
        let inspected: Value = serde_json::from_str(&inspected)
            .map_err(|_| cleanup_pending("Could not inspect stopped Agent"))?;
        let id = inspected["Id"]
            .as_str()
            .ok_or_else(|| cleanup_pending("Stopped Agent omitted its container ID"))?;
        if container_ids(id)?.len() != 1 {
            return Err(cleanup_pending(
                "Stopped Agent omitted its full container ID",
            ));
        }
        let owner = self
            .owner
            .strip_prefix(&format!("{OWNER_LABEL}="))
            .ok_or_else(|| Error::internal("Managed Docker owner is invalid"))?;
        let container = inspected_owned_container(id, owner, &inspected)?
            .ok_or_else(|| cleanup_pending("Stopped Agent has a different owner"))?;
        if container.session_id.as_deref() != attempt["session_id"].as_str()
            || container.attempt_id.as_deref() != attempt["id"].as_str()
        {
            return Err(cleanup_pending(
                "Stopped Agent has a different attempt binding",
            ));
        }
        // Called only after confirmed launch, socket teardown and successful
        // CAD scope close/drain. The Agent is the sole remaining resource;
        // neither a detached create nor a new build can appear after this seal.
        store.record_stop_recovery_ready(
            attempt["id"].as_str().unwrap(),
            owner,
            id,
            &self.daemon_id,
        )?;
        Ok(id.to_owned())
    }

    async fn recover_sealed_stop(
        &self,
        store: &Store,
        receipt: &Value,
        observed: &[OwnedContainer],
    ) -> Result<bool> {
        let aid = receipt["attempt_id"].as_str().unwrap();
        let sid = receipt["session_id"].as_str().unwrap();
        let Some(seal) = store.stop_recovery_ready(aid)? else {
            return Ok(false);
        };
        let cid = seal["agent_container_id"].as_str().unwrap();
        if seal["daemon_id"] != self.daemon_id
            || self.owner != format!("{OWNER_LABEL}={}", seal["owner"].as_str().unwrap())
            || observed.iter().any(|row| {
                (row.id == cid
                    && (row.session_id.as_deref() != Some(sid)
                        || row.attempt_id.as_deref() != Some(aid)))
                    || (row.attempt_id.as_deref() == Some(aid) && row.id != cid)
            })
        {
            return Ok(false);
        }
        if self.call(&["info", "--format", "{{.ID}}"]).await? != self.daemon_id {
            return Ok(false);
        }
        // A persisted closed/drained scope supplies the complete resource set.
        // This exact-CID absence check is not inference from an empty owner list.
        // If still present, revalidate ownership before deleting anything.
        let listed = self
            .call(&[
                "container",
                "ls",
                "--all",
                "--quiet",
                "--no-trunc",
                "--filter",
                &format!("id={cid}"),
            ])
            .await?;
        let ids = container_ids(&listed)?;
        if !ids.is_empty() {
            if ids != [cid] {
                return Err(cleanup_pending("Stopped Agent CID lookup was ambiguous"));
            }
            let inspected = self
                .call(&[
                    "container",
                    "inspect",
                    "--format",
                    r#"{"Id":{{json .Id}},"Config":{"Labels":{{json .Config.Labels}}}}"#,
                    cid,
                ])
                .await?;
            let inspected: Value = serde_json::from_str(&inspected)
                .map_err(|_| cleanup_pending("Could not inspect recovery Agent"))?;
            let Some(container) =
                inspected_owned_container(cid, seal["owner"].as_str().unwrap(), &inspected)?
            else {
                return Ok(false);
            };
            if container.session_id.as_deref() != Some(sid)
                || container.attempt_id.as_deref() != Some(aid)
            {
                return Ok(false);
            }
            self.remove_id(cid).await?;
        }
        if self.call(&["info", "--format", "{{.ID}}"]).await? != self.daemon_id {
            return Ok(false);
        }
        store.record_stop_cleanup(aid, "cleaned")?;
        Ok(true)
    }

    async fn launch(&self, name: &str, attempt: &Value, socket: &Path) -> Result<()> {
        let coordinator = self
            .source_agent_image
            .as_ref()
            .filter(|_| is_source_goal(attempt["goal"].as_str().unwrap()));
        let image = coordinator.unwrap_or(&self.image);
        let workspace = attempt["workspace_path"].as_str().unwrap();
        let owner = fs::metadata(socket)?;
        let host_user = format!("{}:{}", owner.uid(), owner.gid());
        let user = self.user.as_deref().unwrap_or(&host_user);
        let socket = socket
            .to_str()
            .ok_or_else(|| Error::internal("Agent socket path is not UTF-8"))?;
        if workspace.contains(',') || socket.contains(',') {
            return Err(Error::new(
                422,
                "invalid_agent_path",
                "Docker mount paths cannot contain commas",
            ));
        }
        let workspace_mount = format!("type=bind,source={workspace},target=/work");
        let socket_mount = format!("type=bind,source={socket},target={CONTAINER_SOCKET},readonly");
        let session_label = format!(
            "io.marker.session={}",
            attempt["session_id"].as_str().unwrap()
        );
        let id = attempt["id"].as_str().unwrap();
        let attempt_label = format!("io.marker.attempt={id}");
        let mut args = vec![
            "run",
            "--detach",
            "--pull",
            "never",
            "--name",
            name,
            "--label",
            &self.owner,
            "--label",
            &session_label,
            "--label",
            &attempt_label,
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--mount",
            &workspace_mount,
            "--mount",
            &socket_mount,
            "--user",
            user,
            "--init",
        ];
        if self.bundled_agent && coordinator.is_none() {
            args.extend(["--entrypoint", "/app/bin/cad-agent"]);
        }
        args.extend([
            image,
            "--attempt",
            id,
            "--api",
            "http://localhost",
            "--api-socket",
            CONTAINER_SOCKET,
            "--workspace",
            "/work",
        ]);
        self.bounded(DOCKER_LAUNCH_TIMEOUT, &args).await?;
        Ok(())
    }

    async fn build_source(
        &self,
        job: &(impl serde::Serialize + Sync),
        name: &str,
        builds: &AttemptBuilds,
        mut cancel: watch::Receiver<bool>,
    ) -> (Result<SnapshotInput>, Result<()>, CadRunnerObservation) {
        let mut observation = CadRunnerObservation::default();
        if *cancel.borrow() {
            observation.status = "cancelled";
            return (Err(cancelled_build()), Ok(()), observation);
        }
        let input = match serde_json::to_vec(job) {
            Ok(input) => input,
            Err(error) => return (Err(error.into()), Ok(()), observation),
        };
        let mut create_uncertain = false;
        let mut process = None;
        let session_label = format!("io.marker.session={}", builds.session_id);
        let attempt_label = format!("io.marker.attempt={}", builds.attempt_id);
        let result = async {
            // Do not select cancellation against create: the daemon could still
            // create this name after the CLI is dropped. Always settle it first.
            let created = self
                .bounded(DOCKER_LAUNCH_TIMEOUT, &[
                    "create",
                    "--name",
                    name,
                    "--label",
                    &self.owner,
                    "--label",
                    &session_label,
                    "--label",
                    &attempt_label,
                    "--pull",
                    "never",
                    "--interactive",
                    "--network",
                    "none",
                    "--read-only",
                    "--cap-drop",
                    "ALL",
                    "--security-opt",
                    "no-new-privileges",
                    "--user",
                    "65532:65532",
                    "--ulimit",
                    "cpu=45:50",
                    "--ulimit",
                    "nproc=32:32",
                    "--ulimit",
                    "fsize=8388608:8388608",
                    "--tmpfs",
                    "/tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777",
                    "--log-driver",
                    "none",
                    "--entrypoint",
                    "/usr/bin/env",
                    &self.image,
                    "-i",
                    "PATH=/usr/local/bin:/usr/bin:/bin",
                    "HOME=/tmp",
                    "XDG_CACHE_HOME=/tmp",
                    "OMP_NUM_THREADS=1",
                    "OPENBLAS_NUM_THREADS=1",
                    "python",
                    "-I",
                    "-B",
                    "/app/cad_samples/source_runner/__main__.py",
                ])
                .await;
            // A nonzero CLI result can also be a lost daemon response. Our
            // error envelope cannot prove that create never reached Docker.
            create_uncertain = created.is_err();
            let created = created?;
            // This is the exact create response, not a name lookup or a claim
            // that the created container has started running.
            observation.container_id = (created.len() == 64
                && created.bytes().all(|byte| byte.is_ascii_hexdigit()))
            .then_some(created);
            if *cancel.borrow() {
                return Err(cancelled_build());
            }
            observation.status = "start_requested";
            process = Some(
                self.command(&["start", "--attach", "--interactive", name])
                    .stdin(Stdio::piped())
                    .stdout(Stdio::piped())
                    .stderr(Stdio::null())
                    .spawn()?,
            );
            let runner_started = Instant::now();
            // Keep Child outside the selected future. Cancellation drops I/O,
            // not the Docker CLI; remove the container before reaping the CLI.
            let child = process.as_mut().unwrap();
            let execution = async {
                let mut stdin = child.stdin.take().unwrap();
                let mut stdout = child.stdout.take().unwrap().take(12 * 1024 * 1024 + 1);
                let mut bytes = Vec::new();
                let (_, size, status) = tokio::try_join!(
                    async {
                        stdin.write_all(&input).await?;
                        drop(stdin);
                        Ok(())
                    },
                    async {
                        let size = stdout.read_to_end(&mut bytes).await?;
                        if stdout.limit() == 0 {
                            return Err(std::io::Error::other("CAD result exceeds limit"));
                        }
                        Ok(size)
                    },
                    child.wait(),
                )?;
                if status.success() && size > 0 {
                    Ok(bytes)
                } else {
                    Err(std::io::Error::other(
                        "CAD runner did not return a snapshot",
                    ))
                }
            };
            let outcome = tokio::select! {
                biased;
                _ = cancelled(&mut cancel) => {
                    observation.elapsed_ms = Some(runner_started.elapsed().as_millis().min(u128::from(u64::MAX)) as u64);
                    return Err(cancelled_build());
                },
                result = timeout(Duration::from_secs(70), execution) => result,
            };
            // Attach CLI spawn through response/exit observation. This includes
            // IPC and runner work, not pure CAD-kernel time or later cleanup.
            observation.elapsed_ms =
                Some(runner_started.elapsed().as_millis().min(u128::from(u64::MAX)) as u64);
            let bytes = outcome
                .map_err(|_| {
                    Error::new(
                        422,
                        "source_build_timeout",
                        "CAD build exceeded its time limit",
                    )
                })?
                .map_err(|_| {
                    Error::new(
                        422,
                        "source_build_failed",
                        "Isolated CAD runner failed to return a snapshot",
                    )
                })?;
            observation.decode(&bytes)
        }
        .await;
        observation.returned(&result);
        if let Some(child) = &mut process {
            drop(child.stdin.take());
            drop(child.stdout.take());
        }
        let mut cleanup = self.remove(name).await;
        if let Some(mut child) = process {
            match timeout(DOCKER_TIMEOUT, child.wait()).await {
                Ok(Ok(_)) => {}
                other => {
                    let _ = timeout(DOCKER_TIMEOUT, child.kill()).await;
                    cleanup = Err(cleanup_pending(format!(
                        "CAD attach process did not settle for {name}: {other:?}"
                    )));
                }
            }
        }
        if create_uncertain {
            // An absent name after a failed create call is not proof that the
            // daemon will not finish creating it later. Never permit takeover.
            cleanup = Err(cleanup_pending(format!(
                "CAD create outcome is unknown for {name}; restart cleanup is required"
            )));
        }
        (result, cleanup, observation)
    }

    async fn check_mounts(&self, store: &Store, socket_dir: &Path) -> Result<String> {
        let workspace = tempfile::tempdir_in(store.root())?;
        let socket = socket_dir.join(format!("{}.sock", uuid::Uuid::new_v4()));
        let listener = std::os::unix::net::UnixListener::bind(&socket).map_err(|error| {
            Error::internal(format!(
                "Cannot bind an Agent socket in {}: {error}",
                socket_dir.display()
            ))
        })?;
        let result = self.probe_identity(workspace.path(), &socket).await;
        drop(listener);
        fs::remove_file(socket)?;
        result
    }

    async fn probe_identity(&self, workspace: &Path, socket: &Path) -> Result<String> {
        fs::set_permissions(socket, fs::Permissions::from_mode(0o600))?;
        let mount_path = |path: &Path, target: &str| -> Result<String> {
            let source = path
                .to_str()
                .filter(|name| !name.contains(','))
                .ok_or_else(|| {
                    Error::internal("Agent mount paths must be UTF-8 and cannot contain commas")
                })?;
            Ok(format!("type=bind,source={source},target={target}"))
        };
        let workspace_mount = mount_path(workspace, "/work")?;
        let socket_mount = format!("{},readonly", mount_path(socket, CONTAINER_SOCKET)?);
        // This throwaway probe starts as namespace root for stat, then switches
        // to the owner observed on both real mounts. The CAD Agent has no caps.
        let code = r#"
import os, socket
from pathlib import Path
work = os.stat('/work')
sock = os.stat('/run/marker-agent.sock')
assert (work.st_uid, work.st_gid) == (sock.st_uid, sock.st_gid), 'Agent mounts have different owners'
if os.getegid() != work.st_gid:
    os.setgid(work.st_gid)
if os.geteuid() != work.st_uid:
    os.setuid(work.st_uid)
Path('/work/.probe').write_bytes(b'ok')
with socket.socket(socket.AF_UNIX) as client:
    client.connect('/run/marker-agent.sock')
print(f'{work.st_uid}:{work.st_gid}')
"#;
        let identity = self
            .bounded(
                DOCKER_LAUNCH_TIMEOUT,
                &[
                    "run",
                    "--rm",
                    "--pull",
                    "never",
                    "--network",
                    "none",
                    "--read-only",
                    "--cap-drop",
                    "ALL",
                    "--cap-add",
                    "SETUID",
                    "--cap-add",
                    "SETGID",
                    "--security-opt",
                    "no-new-privileges",
                    "--user",
                    "0:0",
                    "--mount",
                    &workspace_mount,
                    "--mount",
                    &socket_mount,
                    "--entrypoint",
                    "python",
                    &self.image,
                    "-B",
                    "-c",
                    code,
                ],
            )
            .await
            .map_err(|error| {
                Error::new(
                    error.status,
                    error.code,
                    format!(
                        "Rootless Agent mount check failed for {}: {}",
                        workspace.display(),
                        error.message
                    ),
                )
            })?;
        let numeric = identity
            .split_once(':')
            .is_some_and(|(uid, gid)| uid.parse::<u32>().is_ok() && gid.parse::<u32>().is_ok());
        if !numeric {
            return Err(Error::internal(
                "Agent mount check did not return a numeric UID:GID",
            ));
        }
        Ok(identity)
    }
}

struct AgentSocket {
    path: PathBuf,
    task: JoinHandle<()>,
}

impl AgentSocket {
    fn bind(
        store: Arc<Store>,
        cad: Option<Arc<CadWorker>>,
        directory: &Path,
        attempt: &Value,
        source_runner: Option<SourceRunner>,
    ) -> Result<Self> {
        let id = attempt["id"].as_str().unwrap();
        let base = attempt["base_preview_id"].as_str();
        let path = directory.join(format!("{id}.sock"));
        let listener = UnixListener::bind(&path)?;
        if let Err(error) = fs::set_permissions(&path, fs::Permissions::from_mode(0o600)) {
            let _ = fs::remove_file(&path);
            return Err(error.into());
        }
        let router = agent_socket_router(store, cad, id, base, source_runner);
        let task = tokio::spawn(async move {
            if let Err(error) = axum::serve(listener, router).await {
                eprintln!("Agent socket: {error}");
            }
        });
        Ok(Self { path, task })
    }
}

impl Drop for AgentSocket {
    fn drop(&mut self) {
        self.task.abort();
        if let Err(error) = fs::remove_file(&self.path) {
            eprintln!("Agent socket cleanup: {error}");
        }
    }
}

struct ResumeRequest {
    attempt_id: String,
    input: ResumeAttempt,
    response: oneshot::Sender<Result<Value>>,
}

enum Preparation {
    Model(crate::provider::Selection),
    ImportFcstd,
}

enum Exit {
    NoCoordinator,
    Stopped,
    Revised,
    LaunchFailed(Option<Error>),
    Unplanned(Option<String>),
    Resumed(Value, oneshot::Sender<Result<Value>>),
}

struct ManagedSession {
    _writer: crate::projects::ManagedSlot,
    // The receipt is already committed when it is published here. Docker only
    // reconciles the latest target, which may change during launch or cleanup.
    target: watch::Sender<Value>,
    resume: mpsc::Sender<ResumeRequest>,
    blocked: bool,
    stopping: bool,
}

pub struct AgentSupervisor {
    store: Arc<Store>,
    cad: Option<Arc<CadWorker>>,
    runtime: Runtime,
    _lock: File,
    sessions: Mutex<HashMap<String, ManagedSession>>,
    shutdown: watch::Sender<bool>,
    changed: Notify,
}

impl AgentSupervisor {
    pub(crate) fn cad_worker(&self) -> Option<Arc<CadWorker>> {
        self.cad.clone()
    }

    pub async fn open(
        store: Arc<Store>,
        socket: PathBuf,
        image: String,
        check_mounts: bool,
        cad_python: Option<PathBuf>,
        source_options: SourceAgentOptions,
    ) -> Result<Arc<Self>> {
        let lock = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(store.root().join("agent-supervisor.lock"))?;
        lock.try_lock().map_err(|error| {
            Error::new(
                503,
                "agent_manager_lock",
                format!("Cannot lock Agent manager directory: {error}"),
            )
        })?;
        let mut docker = Docker {
            host: format!("unix://{}", socket.display()),
            daemon_id: String::new(),
            image,
            source_agent_image: None,
            bundled_agent: false,
            user: None,
            owner: format!(
                "{OWNER_LABEL}={:x}",
                Sha256::digest(store.root().as_os_str().as_encoded_bytes())
            ),
        };
        let security = docker
            .call(&["info", "--format", "{{json .SecurityOptions}}"])
            .await?;
        let options: Vec<String> = serde_json::from_str(&security)?;
        if !options.iter().any(|option| option == "name=rootless") {
            return Err(Error::new(
                503,
                "docker_not_rootless",
                "Managed Agents require a rootless Docker daemon",
            ));
        }
        docker.daemon_id = docker.call(&["info", "--format", "{{.ID}}"]).await?;
        if docker.daemon_id.is_empty() {
            return Err(cleanup_pending("Docker daemon identity is unavailable"));
        }
        docker.image = docker
            .call(&["image", "inspect", "--format", "{{.Id}}", &docker.image])
            .await?;
        // Published workbench images include both the coordinator and the
        // isolated exporter but normally boot the API or the queue poller.
        // Resolve the immutable image first. Keep standalone Agent entrypoints.
        if std::env::var_os("MARKER_PROVIDER_ACCESS_FILE").is_some() {
            let entry = docker
                .call(&[
                    "image",
                    "inspect",
                    "--format",
                    "{{json .Config.Entrypoint}}",
                    &docker.image,
                ])
                .await?;
            let args: Value = serde_json::from_str(&entry)?;
            docker.bundled_agent = matches!(
                args[1].as_str(),
                Some("/app/deploy/worker-entrypoint.py" | "/app/deploy/compose-api-entrypoint.py")
            );
        }
        if let Some(image) = source_options.image {
            docker.source_agent_image = Some(
                docker
                    .call(&["image", "inspect", "--format", "{{.Id}}", &image])
                    .await?,
            );
        }
        let recovered = docker.recover_interrupted(&store).await?;
        Self::fence_interrupted_dialogues(&store)?;
        let socket_dir = store.root().join("agent-sockets");
        fs::create_dir_all(&socket_dir)?;
        fs::set_permissions(&socket_dir, fs::Permissions::from_mode(0o700))?;
        for entry in fs::read_dir(&socket_dir)? {
            let entry = entry?;
            if entry.file_type()?.is_socket() {
                fs::remove_file(entry.path())?;
            }
        }
        if check_mounts {
            docker.user = Some(docker.check_mounts(&store, &socket_dir).await?);
            eprintln!(
                "Agent mount check passed as {}",
                docker.user.as_deref().unwrap()
            );
        }
        // Only a durable closed/drained-scope seal can complete an interrupted
        // stop. Legacy or uncertain stops cannot rely on an empty owner list.
        let mut sessions = HashMap::new();
        for receipt in store.unsettled_stops()? {
            let id = receipt["attempt_id"].as_str().unwrap();
            let sid = receipt["session_id"].as_str().unwrap().to_owned();
            match docker
                .recover_sealed_stop(&store, &receipt, &recovered)
                .await
            {
                Ok(true) => continue,
                Ok(false) => {}
                Err(error) => {
                    eprintln!(
                        "Stop cleanup remains unconfirmed for {id}: {}",
                        error.message
                    );
                }
            }
            store.record_stop_cleanup(id, "blocked")?;
            let (target, _) = watch::channel(store.attempt(id)?);
            let (resume, _) = mpsc::channel(1);
            sessions.insert(
                sid.clone(),
                ManagedSession {
                    _writer: store.managed_writers.hold(&sid),
                    target,
                    resume,
                    blocked: true,
                    stopping: true,
                },
            );
        }
        let (shutdown, _) = watch::channel(false);
        Ok(Arc::new(Self {
            store,
            cad: cad_python.map(CadWorker::new).map(Arc::new),
            runtime: Runtime::Desktop(docker, socket_dir),
            _lock: lock,
            sessions: Mutex::new(sessions),
            shutdown,
            changed: Notify::new(),
        }))
    }

    pub(crate) async fn start_parameters(
        self: Arc<Self>,
        sid: String,
        input: ParameterSubmission<StartParameterEdit>,
    ) -> Result<(bool, Value)> {
        let mut sessions = self.sessions.lock().await;
        let (created, attempt) =
            crate::parameters::submit(&self.store, &sid, input, |tx, edit| {
                let goal = self.store.parameter_edit_goal_in(tx, &sid, edit)?;
                self.check_start(&sessions, &sid)?;
                self.store.start_attempt_in(tx, &sid, goal, false)
            })?;
        if created {
            self.register(&mut sessions, sid, attempt.clone(), None);
        }
        Ok((created, attempt))
    }

    fn check_start(&self, sessions: &HashMap<String, ManagedSession>, sid: &str) -> Result<()> {
        if *self.shutdown.borrow() || sessions.contains_key(sid) {
            return Err(Error::new(
                409,
                "agent_busy",
                "A managed Agent already owns this session or is being cleaned up",
            ));
        }
        Ok(())
    }

    fn register(
        self: &Arc<Self>,
        sessions: &mut HashMap<String, ManagedSession>,
        sid: String,
        attempt: Value,
        prepare: Option<Preparation>,
    ) {
        let planning = prepare.map(|action| (attempt["id"].as_str().unwrap().to_owned(), action));
        let (resume, requests) = mpsc::channel(1);
        let (target, latest) = watch::channel(attempt);
        sessions.insert(
            sid.clone(),
            ManagedSession {
                _writer: self.store.managed_writers.hold(&sid),
                target,
                resume,
                blocked: false,
                stopping: false,
            },
        );
        let manager = self.clone();
        tokio::spawn(async move { manager.supervise(&sid, latest, requests, planning).await });
    }

    pub(crate) async fn accept_message(
        self: Arc<Self>,
        input: crate::conversation::PreparedMessage,
        mut model: Option<crate::provider::Selection>,
    ) -> Result<(bool, Value)> {
        let mut sessions = self.sessions.lock().await;
        let stopped = *self.shutdown.borrow();
        let admission = crate::conversation::MessageAdmission {
            busy: stopped || sessions.contains_key(&input.sid),
            blocked: stopped
                || sessions
                    .get(&input.sid)
                    .is_some_and(|slot| slot.blocked || slot.stopping),
        };
        let result = crate::conversation::persist(&self.store, input, admission, model.as_mut())?;
        let dispatch = &result.1["source_dispatch"];
        if result.0
            && matches!(
                dispatch["decision"].as_str(),
                Some("provider_source" | "freecad_file" | "fcstd_import" | "fcstd_parameter")
            )
        {
            let attempt = self
                .store
                .attempt(dispatch["attempt_id"].as_str().ok_or_else(Error::missing)?)?;
            let sid = attempt["session_id"]
                .as_str()
                .ok_or_else(Error::missing)?
                .to_owned();
            // FCStd is a data-only input. Neither file action enters the model planner.
            let prepare = if dispatch["decision"] == "fcstd_import" {
                Some(Preparation::ImportFcstd)
            } else {
                model.map(Preparation::Model)
            };
            self.register(&mut sessions, sid, attempt, prepare);
        }
        Ok(result)
    }

    async fn build_source(
        self: Arc<Self>,
        builds: Arc<AttemptBuilds>,
        id: String,
        input: BuildSource,
    ) -> Result<Value> {
        use base64::{Engine, engine::general_purpose::STANDARD};
        let mut trace = CadBuildTrace {
            clock: StageClock::start(),
            tool_call_id: input.tool_call_id.clone(),
        };
        let revision = input.input_revision;
        let attempt = id.clone();
        let store = self.store.clone();
        let mut job = crate::api::run(store, move |s| s.source_build_job(&attempt, input)).await?;
        let name = format!("marker-cad-source-{}", uuid::Uuid::new_v4());
        let scope = builds.clone();
        let mut cancel = builds.cancel.subscribe();
        let owner = name.clone();
        let work = async move {
            use crate::provider::source::{Decision, RepairDecision};
            let mut review = scope.review.lock().await.take();
            let mut retried = false;
            loop {
                record_cad_trace(
                    self.store.clone(),
                    &id,
                    revision,
                    trace.record(
                        "requested",
                        &CadRunnerObservation::default(),
                        None,
                        None,
                        None,
                    ),
                )
                .await;
                let (snapshot, cleanup, observation) = self
                    .runtime
                    .build_source(&job, &name, &scope, cancel.clone())
                    .await;
                // Finished means the runner/cleanup phase only; validation and
                // archive ownership still pass through the original fences.
                record_cad_trace(
                    self.store.clone(),
                    &id,
                    revision,
                    trace.record(
                        "finished",
                        &observation,
                        Some(cleanup.is_ok()),
                        cleanup.as_ref().err().or(snapshot.as_ref().err()),
                        None,
                    ),
                )
                .await;
                if snapshot.is_err() && cleanup.is_ok() && !*scope.cancel.borrow() {
                    if let (Some(fault), Some(grant)) = (
                        observation.draft_error,
                        review.as_mut().filter(|m| m.can_repair()),
                    ) {
                        retried = true;
                        let patch = tokio::select! {
                            biased;
                            _ = cancelled(&mut cancel) => return (Err(cancelled_build()), cleanup),
                            result = fault.repair(&self.store, &id, revision, &job, grant, scope.project.as_ref()) => result,
                        };
                        match patch {
                            Ok(RepairDecision::Rebuild(corrected)) => {
                                // The old container is gone. The same attempt
                                // owns the next run and its stop signal.
                                job.files
                                    .insert(crate::source_project::ENTRYPOINT.into(), corrected);
                                trace.clock = StageClock::start();
                                continue;
                            }
                            Ok(RepairDecision::Finish(done)) => {
                                let failure = snapshot.err().expect("failed CAD operation");
                                let result = crate::api::run(self.store.clone(), move |s| {
                                    if *scope.cancel.borrow() {
                                        return Err(cancelled_build());
                                    }
                                    let model = review.ok_or_else(Error::missing)?;
                                    if model.has_draft() {
                                        return model.retain(s, failure, Some(done));
                                    }
                                    // The model may ask or explain even without
                                    // a preview. The private build RPC must not
                                    // pass an invented snapshot to the caller.
                                    model.finish_failed(s, done)?;
                                    Err(failure)
                                })
                                .await;
                                return (result, cleanup);
                            }
                            Err(_) => {}
                        }
                    }
                    if retried
                        && !review.as_ref().is_some_and(|m| m.has_draft())
                        && !snapshot.as_ref().is_err_and(|e| e.code == "snapshot_limit")
                    {
                        let _ = crate::provider::source::repair_failed(
                            &self.store,
                            &id,
                            revision,
                            observation.draft_error,
                        );
                    }
                }
                let checked = async {
                    if let Err(error) = &cleanup {
                        return Err(copy_error(error));
                    }
                    let snapshot = snapshot?;
                    if *scope.cancel.borrow() {
                        return Err(cancelled_build());
                    }
                    if snapshot.source_files.len() != job.files.len() + 1
                        || !snapshot.source_files.contains_key("inventory.json")
                        || job.files.iter().any(|(name, text)| {
                            snapshot.source_files.get(name) != Some(&STANDARD.encode(text))
                        })
                    {
                        return Err(Error::invalid(
                            "CAD runner did not return the exact edited source",
                        ));
                    }
                    crate::api::run(self.store.clone(), move |_| {
                        crate::snapshot::validate(snapshot).map(Arc::new)
                    })
                    .await
                }
                .await;
                let draft = match checked {
                    Ok(snapshot) => snapshot,
                    Err(error) => {
                        return scope
                            .retain_on_error(self.store.clone(), review, error, cleanup)
                            .await;
                    }
                };
                let completion = if let Some(model) = &mut review {
                    let decision = tokio::select! {
                        biased;
                        _ = cancelled(&mut cancel)=>return (Err(cancelled_build()),cleanup),
                        next = model.advance(&self.store, draft.clone(), crate::provider::source::Subject::Source(&mut job),
                            self.cad_worker(), scope.project.as_ref()) => next,
                    };
                    match decision {
                        Ok(Decision::Rebuild) => {
                            trace.clock = StageClock::start();
                            retried = false;
                            continue;
                        }
                        Ok(Decision::Finish(done)) => Some(done),
                        Err(error) => {
                            return scope
                                .retain_on_error(self.store.clone(), review, error, cleanup)
                                .await;
                        }
                    }
                } else {
                    None
                };
                let archive_attempt = id.clone();
                let result = crate::api::run(self.store.clone(), move |s| {
                    if *scope.cancel.borrow() {
                        return Err(cancelled_build());
                    }
                    if let Some((model, done)) = review.zip(completion) {
                        return model.archive(s, done);
                    }
                    let mut db = s.connection()?;
                    let tx =
                        db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
                    crate::step_import::reject_generic(&tx, &archive_attempt)?;
                    let preview =
                        s.archive_validated(&tx, &archive_attempt, revision, true, true, &draft)?;
                    tx.commit()?;
                    Ok(preview)
                })
                .await;
                if let Ok(preview) = &result {
                    record_cad_trace(
                        self.store.clone(),
                        &id,
                        revision,
                        trace.record("archived", &observation, Some(true), None, Some(preview)),
                    )
                    .await;
                }
                return (result, cleanup);
            }
        };
        let response = builds.register(owner, work).await?;
        response
            .await
            .map_err(|_| cleanup_pending("CAD build task did not return a result"))?
    }

    // Use the same mount-free, cancellable CAD scope as source builds, but
    // never load project code, launch an Agent or grant a patch tool.
    async fn process_fcstd(
        self: &Arc<Self>,
        builds: Arc<AttemptBuilds>,
        attempt: &Value,
    ) -> Result<Value> {
        use base64::{Engine, engine::general_purpose::STANDARD};
        let id = builds.attempt_id.clone();
        use crate::provider::source::{Decision, Subject};
        let mut job = {
            let db = self.store.connection()?;
            let a = crate::store::fence(
                &db,
                &id,
                attempt["input_revision"]
                    .as_i64()
                    .ok_or_else(Error::missing)?,
                true,
            )?;
            let data = if let Some(edit) = attempt.get("box_edit") {
                let (parent, ..) = crate::fcstd::Target::bound(&db, &a)?;
                parent.expected_parameters(edit)?;
                parent.bytes
            } else {
                crate::message_files::frozen_fcstd(&db, &id)?
            };
            json!({"frozen_fcstd":STANDARD.encode(data), "model_uid":a["model_uid"],"box_edit":attempt["box_edit"]})
        };
        let manager = self.clone();
        let scope = builds.clone();
        let name = format!("marker-cad-source-{}", uuid::Uuid::new_v4());
        let owner = name.clone();
        let work = async move {
            let mut grant = scope.review.lock().await.take();
            let mut cancel = scope.cancel.subscribe();
            loop {
                let (result, cleanup, _) = manager
                    .runtime
                    .build_source(&job, &name, &scope, cancel.clone())
                    .await;
                let snapshot = match result {
                    Ok(snapshot) if cleanup.is_ok() && !*scope.cancel.borrow() => snapshot,
                    Ok(_) => return (Err(cancelled_build()), cleanup),
                    Err(error) => {
                        return scope
                            .retain_on_error(manager.store.clone(), grant, error, cleanup)
                            .await;
                    }
                };
                // An explicit file import is never a model session. Only a
                // live typed edit can observe or refine its checked document.
                if job["box_edit"].is_null() {
                    let value = crate::api::run(manager.store.clone(), move |s| {
                        s.archive_fcstd(&id, snapshot)
                    })
                    .await;
                    return (value, cleanup);
                }
                let Some(model) = &mut grant else {
                    return (Err(Error::missing()), cleanup);
                };
                let attempt = id.clone();
                let edit = job["box_edit"].clone();
                let checked = crate::api::run(manager.store.clone(), move |store| {
                    let parent = {
                        let db = store.connection()?;
                        let row = crate::store::attempt(&db, &attempt)?;
                        crate::fcstd::Target::bound(&db, &row)?.0
                    };
                    crate::snapshot::validate_box_copy(snapshot, &parent, &edit).map(Arc::new)
                })
                .await;
                let draft = match checked {
                    Ok(snapshot) => snapshot,
                    Err(error) => {
                        return scope
                            .retain_on_error(manager.store.clone(), grant, error, cleanup)
                            .await;
                    }
                };
                let decision = tokio::select! {
                    biased;
                    _ = cancelled(&mut cancel) => return (Err(cancelled_build()),cleanup),
                    next = model.advance(&manager.store, draft.clone(), Subject::Document(&mut job["box_edit"]),
                        manager.cad_worker(),scope.project.as_ref()) => next,
                };
                match decision {
                    Ok(Decision::Rebuild) => continue,
                    Ok(Decision::Finish(done)) => {
                        let value = crate::api::run(manager.store.clone(), move |s| {
                            if *scope.cancel.borrow() {
                                return Err(cancelled_build());
                            }
                            grant.ok_or_else(Error::missing)?.archive(s, done)
                        })
                        .await;
                        return (value, cleanup);
                    }
                    Err(error) => {
                        return scope
                            .retain_on_error(manager.store.clone(), grant, error, cleanup)
                            .await;
                    }
                }
            }
        };
        let response = builds.register(owner, work).await?;
        response
            .await
            .map_err(|_| cleanup_pending("FCStd import did not finish"))?
    }

    pub async fn stop_attempt(&self, sid: &str, aid: &str, revision: i64) -> Result<Value> {
        let mut sessions = self.sessions.lock().await;
        // Replays identify the original request, never the current successor.
        if let Some(receipt) = self.store.stop_receipt(sid, aid, revision)? {
            return Ok(receipt);
        }
        self.running_attempt(aid)?;
        self.ready_session(&sessions, sid, aid)?;
        let receipt = self.store.request_stop(sid, aid, revision)?;
        let slot = sessions.get_mut(sid).unwrap();
        slot.stopping = true;
        // Wake the existing supervisor, including a launch already in flight.
        // It must finish the create/cleanup barrier before releasing admission.
        slot.target.send_replace(self.store.attempt(aid)?);
        Ok(receipt)
    }

    pub async fn replace(&self, attempt_id: String, input: ResumeAttempt) -> Result<Value> {
        let attempt = self.running_attempt(&attempt_id)?;
        let sessions = self.sessions.lock().await;
        let slot = self.ready_session(
            &sessions,
            attempt["session_id"].as_str().unwrap(),
            &attempt_id,
        )?;
        let (response, receiver) = oneshot::channel();
        slot.resume
            .try_send(ResumeRequest {
                attempt_id,
                input,
                response,
            })
            .map_err(|_| {
                Error::new(
                    409,
                    "agent_busy",
                    "Managed Agent is replacing a process or needs cleanup",
                )
            })?;
        drop(sessions);
        receiver.await.map_err(|_| {
            Error::new(
                409,
                "agent_not_managed",
                "Agent exited before replacement was requested",
            )
        })?
    }

    pub async fn correct_parameters(
        &self,
        attempt_id: String,
        edit: CorrectParameterEdit,
    ) -> Result<Value> {
        let input = ParameterSubmission {
            submission_id: None,
            edit,
        };
        self.submit_parameter_correction(attempt_id, input)
            .await
            .map(|(_, row)| row)
    }

    pub(crate) async fn submit_parameter_correction(
        &self,
        attempt_id: String,
        input: ParameterSubmission<CorrectParameterEdit>,
    ) -> Result<(bool, Value)> {
        let sessions = self.sessions.lock().await;
        let mut target = None;
        let receipt = crate::parameters::submit(&self.store, &attempt_id, input, |tx, edit| {
            let prior = crate::store::fence(tx, &attempt_id, edit.input_revision, true)?;
            let sid = prior["session_id"].as_str().unwrap();
            target = Some(&self.ready_session(&sessions, sid, &attempt_id)?.target);
            self.store.correct_parameter_edit_in(tx, &prior, edit)
        })?;
        if let Some(target) = target {
            target.send_replace(receipt.1.clone());
        }
        Ok(receipt)
    }

    fn running_attempt(&self, id: &str) -> Result<Value> {
        let attempt = self.store.attempt(id)?;
        if attempt["state"] != "running" {
            return Err(Error::new(
                409,
                "stale_attempt",
                "Attempt is no longer running",
            ));
        }
        Ok(attempt)
    }

    fn ready_session<'a>(
        &self,
        sessions: &'a HashMap<String, ManagedSession>,
        sid: &str,
        id: &str,
    ) -> Result<&'a ManagedSession> {
        let slot = sessions.get(sid).ok_or_else(|| {
            Error::new(
                409,
                "agent_not_managed",
                "No managed Agent owns this session",
            )
        })?;
        if slot.target.borrow()["id"] != id {
            return Err(Error::new(
                409,
                "stale_attempt",
                "Attempt no longer owns the Agent",
            ));
        }
        if slot.blocked || slot.stopping || *self.shutdown.borrow() {
            return Err(Error::new(
                409,
                "agent_busy",
                "Managed Agent is being cleaned up",
            ));
        }
        Ok(slot)
    }

    pub async fn stop(&self) {
        self.shutdown.send_replace(true);
        // Each Docker phase remains bounded. Do not cut off a create/remove
        // barrier with the old, shorter global 60-second timeout.
        loop {
            let notice = self.changed.notified();
            {
                let sessions = self.sessions.lock().await;
                if sessions.values().all(|slot| slot.blocked) {
                    if !sessions.is_empty() {
                        eprintln!(
                            "Some managed Agent/CAD containers require cleanup on API restart"
                        );
                    }
                    break;
                }
            }
            notice.await;
        }
    }

    async fn supervise(
        self: &Arc<Self>,
        sid: &str,
        mut latest: watch::Receiver<Value>,
        mut requests: mpsc::Receiver<ResumeRequest>,
        mut planning: Option<(String, Preparation)>,
    ) {
        let mut retried_id = None;
        let mut shutdown = self.shutdown.subscribe();
        loop {
            let attempt = {
                let mut sessions = self.sessions.lock().await;
                let attempt = latest.borrow_and_update().clone();
                if *shutdown.borrow() || !self.is_running(attempt["id"].as_str().unwrap()) {
                    if *shutdown.borrow() {
                        self.fail_target(&attempt);
                    }
                    // No launch started for this target. Any previous scope
                    // reached this loop only after its cleanup was confirmed.
                    if let Err(error) = self
                        .store
                        .record_stop_cleanup(attempt["id"].as_str().unwrap(), "cleaned")
                    {
                        sessions.get_mut(sid).unwrap().blocked = true;
                        eprintln!("Could not record stop cleanup: {}", error.message);
                    } else {
                        sessions.remove(sid);
                    }
                    self.changed.notify_one();
                    return;
                }
                attempt
            };
            if planning
                .as_ref()
                .is_some_and(|(id, _)| attempt["id"] != *id)
            {
                self.fail_target(&attempt);
                continue;
            }
            let id = attempt["id"].as_str().unwrap();
            let name = format!("marker-agent-{id}");
            let mut builds = AttemptBuilds::new(sid, id);
            builds.project = match self.runtime.bind(&self.store, sid, id) {
                Ok(binding) => binding,
                Err(_) => {
                    self.fail_target(&attempt);
                    continue;
                }
            };
            let preparing = planning.take().map(|(_, action)| action);
            let importing = matches!(preparing, Some(Preparation::ImportFcstd));
            let mut job = Some(&attempt);
            let planned;
            if let Some(Preparation::Model(selected)) = preparing {
                let result = tokio::select! {
                    biased;
                    _=shutdown.changed()=>Ok(None),
                    _=latest.changed()=>Ok(None),
                    result=crate::provider::source::plan(self.store.clone(),&attempt,selected,
                        self.cad_worker(),builds.project.as_ref())=>result,
                };
                planned = match result {
                    Ok(Some(plan)) => {
                        *builds.review.get_mut() = plan.review;
                        Some(plan.job)
                    }
                    Ok(None) => None,
                    Err(error) => {
                        eprintln!("Agent plan failed: {}", error.code);
                        self.fail_target(&attempt);
                        None
                    }
                };
                job = planned.as_ref();
            }
            let builds = Arc::new(builds);
            let exit = match job {
                None => Exit::NoCoordinator,
                Some(job) if importing || job.get("box_edit").is_some() => {
                    tokio::select! {
                        biased;
                        _=shutdown.changed()=>(),
                        _=latest.changed()=>(),
                        result=self.process_fcstd(builds.clone(),job)=>{
                            if let Err(error)=result{
                                eprintln!("FCStd import stopped: {}",error.code);
                                self.fail_target(job);
                            }
                        }
                    }
                    Exit::NoCoordinator
                }
                Some(job) => {
                    self.run_agent(
                        job,
                        &name,
                        builds.clone(),
                        &mut latest,
                        &mut requests,
                        &mut shutdown,
                    )
                    .await
                }
            };
            if *shutdown.borrow() {
                // Stop must fence the same revision before cancelling its CAD,
                // just as correction/resume already fence the old attempt.
                self.fail_target(&attempt);
            }
            if matches!(exit, Exit::Unplanned(_) | Exit::LaunchFailed(_)) {
                let sessions = self.sessions.lock().await;
                let slot = &sessions[sid];
                if slot.target.borrow()["id"] == id && self.is_running(id) {
                    // Fence an exited Agent as soon as its exit is seen. A
                    // concurrent correction may already have fenced this ID.
                    // A generated root is authorized only for this message's
                    // attempt. A replacement ID cannot inherit that grant.
                    if matches!(exit, Exit::Unplanned(_))
                        && !*shutdown.borrow()
                        && crate::source_project::ManagedRoot::for_attempt(&attempt).is_none()
                        && retried_id.as_deref() != Some(id)
                        && let Ok(next) = self.store.resume_attempt(
                            id,
                            ResumeAttempt {
                                input_revision: attempt["input_revision"].as_i64().unwrap(),
                            },
                        )
                    {
                        retried_id = next["id"].as_str().map(str::to_owned);
                        slot.target.send_replace(next);
                    } else {
                        self.fail_target(&attempt);
                    }
                }
            }
            builds.close().await;
            let seal_current_stop = {
                let sessions = self.sessions.lock().await;
                let slot = &sessions[sid];
                slot.stopping
                    && slot.target.borrow()["id"] == id
                    && !matches!(exit, Exit::LaunchFailed(_))
            };
            let cleanup = match &self.runtime {
                Runtime::Projects(_) => {
                    // Closing the plan/stage pipe cancels a Docker exec. The broker
                    // acknowledges after that invocation and its runner are gone.
                    self.settle_project(&builds, &mut shutdown).await
                }
                Runtime::Desktop(docker, _) => {
                    if matches!(exit, Exit::NoCoordinator) {
                        builds.drain(Some(docker)).await
                    } else if seal_current_stop {
                        // Seal only the known, fully drained actual invocation. A
                        // queued target or uncertain launch keeps the old fail-closed
                        // behavior. Agent removal follows the durable seal so restart
                        // can confirm its exact remaining resource without guessing.
                        match builds.drain(Some(docker)).await {
                            Err(error) => self.clean_agent(&name, &exit).await.and(Err(error)),
                            Ok(()) => {
                                // A changed daemon or ownership mismatch is not just
                                // missing evidence. Preserve the barrier and never
                                // fall back to deleting a possibly different name.
                                match docker
                                    .seal_stopped_agent(&self.store, &attempt, &name)
                                    .await
                                {
                                    Err(error) => Err(error),
                                    Ok(cid) => {
                                        let removed = docker.remove_id(&cid).await;
                                        match docker.call(&["info", "--format", "{{.ID}}"]).await {
                                            Ok(daemon) if daemon == docker.daemon_id => removed,
                                            _ => Err(cleanup_pending(
                                                "Docker daemon changed during Agent cleanup",
                                            )),
                                        }
                                    }
                                }
                            }
                        }
                    } else {
                        let (agent, cad) = tokio::join!(
                            self.clean_agent(&name, &exit),
                            builds.drain(Some(docker))
                        );
                        agent.and(cad)
                    }
                }
            };
            let launch_unconfirmed = matches!(exit, Exit::LaunchFailed(Some(_)));
            let resume_reply = match exit {
                Exit::Resumed(next, response) => Some((next, response)),
                _ => None,
            };

            // Admission and retiring or blocking a session share this lock.
            // A correction committed during cleanup must be run or failed, never lost.
            let mut sessions = self.sessions.lock().await;
            let slot = sessions.get_mut(sid).unwrap();
            let desired = slot.target.borrow().clone();
            // A failed launch can have an uncertain daemon-side result; do
            // not claim a user stop is cleaned merely after a name lookup.
            let cleanup = cleanup.and_then(|()| {
                if slot.stopping && launch_unconfirmed {
                    Err(cleanup_pending("Stopped Agent launch was not confirmed"))
                } else {
                    self.store.record_stop_cleanup(id, "cleaned")?;
                    // A stopped queued target never launched. Settle it after
                    // the predecessor barrier, even if global shutdown would
                    // otherwise bypass the next supervise-loop iteration.
                    self.store
                        .record_stop_cleanup(desired["id"].as_str().unwrap(), "cleaned")
                }
            });
            if let Err(error) = cleanup {
                self.fail_target(&desired);
                slot.blocked = true;
                for stopped_id in [id, desired["id"].as_str().unwrap()] {
                    if let Err(record_error) = self.store.record_stop_cleanup(stopped_id, "blocked")
                    {
                        eprintln!("Could not record stop cleanup: {}", record_error.message);
                    }
                }
                if let Some((_, response)) = resume_reply {
                    let _ = response.send(Err(error));
                }
                eprintln!(
                    "Managed Agent/CAD for {name} needs cleanup. Blocking this session; cleanup is not confirmed."
                );
                self.changed.notify_one();
                return;
            }
            if let Some((next, response)) = resume_reply {
                let _ = response.send(Ok(next));
            }
            if *shutdown.borrow() {
                self.fail_target(&desired);
            } else if desired["id"] != id {
                continue;
            }
            sessions.remove(sid);
            self.changed.notify_one();
            return;
        }
    }

    async fn run_agent(
        self: &Arc<Self>,
        attempt: &Value,
        name: &str,
        builds: Arc<AttemptBuilds>,
        latest: &mut watch::Receiver<Value>,
        requests: &mut mpsc::Receiver<ResumeRequest>,
        shutdown: &mut watch::Receiver<bool>,
    ) -> Exit {
        let id = attempt["id"].as_str().unwrap();
        let sid = attempt["session_id"].as_str().unwrap();
        let Runtime::Desktop(docker, socket_dir) = &self.runtime else {
            let work = self.stage_project(attempt, builds);
            tokio::pin!(work);
            loop {
                tokio::select! {
                    biased;
                    _=shutdown.changed()=>return Exit::Stopped,
                    _=latest.changed()=>return Exit::Revised,
                    Some(request)=requests.recv()=>{
                        if let Some(exit)=self.resume_request(sid,id,request).await{return exit;}
                    }
                    result=&mut work=>{
                        if let Err(error)=result && self.is_running(id) {
                            eprintln!("Project build failed: {}",error.code);
                            self.fail_target(attempt);
                        }
                        return Exit::NoCoordinator;
                    }
                }
            }
        };
        let goal = attempt["goal"].as_str().unwrap();
        let source_build = self.store.connection().is_ok_and(|db| {
            if crate::source_project::ManagedRoot::for_attempt(attempt).is_some() {
                return crate::provider::source::authorized(&db, id, attempt);
            }
            let Some(patch) = crate::source_edit::SourceGoal::read(goal) else {
                return false;
            };
            if patch.text.is_some() || patch.validate().is_err() {
                return false;
            }
            match &patch.parameter {
                Some(parameter) => attempt["base_preview_id"].as_str().is_some_and(|base| {
                    crate::parameters::verify_source_goal(
                        self.store.root(),
                        &db,
                        base,
                        &patch,
                        parameter,
                    )
                    .is_ok()
                }),
                None => crate::provider::source::authorized(&db, id, attempt),
            }
        });
        let socket = match AgentSocket::bind(
            self.store.clone(),
            self.cad_worker(),
            socket_dir,
            attempt,
            source_build.then(|| SourceRunner {
                supervisor: self.clone(),
                builds,
            }),
        ) {
            Ok(socket) => socket,
            Err(error) => {
                eprintln!("Could not bind Agent socket: {}", error.message);
                return Exit::LaunchFailed(None);
            }
        };
        // Do not cancel Docker run when the target changes. The daemon may
        // still be creating this name. Wait for the outcome before removal.
        if let Err(error) = docker.launch(name, attempt, &socket.path).await {
            eprintln!("Could not launch managed Agent: {}", error.message);
            return Exit::LaunchFailed(Some(error));
        }

        let wait_args = ["wait", name];
        let wait = docker.output(&wait_args);
        tokio::pin!(wait);
        let mut poll = interval(Duration::from_millis(500));
        loop {
            tokio::select! {
                biased;
                _ = shutdown.changed() => break Exit::Stopped,
                _ = latest.changed() => break Exit::Revised,
                Some(request) = requests.recv() => {
                    if let Some(exit)=self.resume_request(sid,id,request).await{break exit;}
                }
                status = &mut wait => {
                    break match status {
                        Ok(code) => Exit::Unplanned((code != "0").then_some(code)),
                        Err(error) => {
                            eprintln!("Cannot wait for Agent: {}", error.message);
                            Exit::Unplanned(None)
                        }
                    };
                }
                _ = poll.tick() => {
                    if self.store.attempt(id).is_ok_and(|entry| matches!(entry["state"].as_str(), Some("superseded" | "failed"))) {
                        break Exit::Stopped;
                    }
                }
            }
        }
    }

    async fn resume_request(&self, sid: &str, id: &str, request: ResumeRequest) -> Option<Exit> {
        let resumed = if request.attempt_id != id {
            Err(Error::new(
                409,
                "stale_attempt",
                "Attempt no longer owns the Agent",
            ))
        } else {
            let sessions = self.sessions.lock().await;
            self.ready_session(&sessions, sid, id).and_then(|slot| {
                let next = self.store.resume_attempt(id, request.input)?;
                slot.target.send_replace(next.clone());
                Ok(next)
            })
        };
        match resumed {
            Ok(next) => Some(Exit::Resumed(next, request.response)),
            Err(error) => {
                let _ = request.response.send(Err(error));
                None
            }
        }
    }

    async fn clean_agent(&self, name: &str, exit: &Exit) -> Result<()> {
        let Runtime::Desktop(docker, _) = &self.runtime else {
            return Err(Error::missing());
        };
        if matches!(exit, Exit::LaunchFailed(None)) {
            return Ok(());
        }
        if let Exit::Unplanned(Some(code)) = exit
            && let Ok(Ok(logs)) = timeout(
                Duration::from_secs(5),
                docker.command(&["logs", "--tail", "10", name]).output(),
            )
            .await
        {
            eprintln!(
                "{name} exited {code}: {} {}",
                String::from_utf8_lossy(&logs.stdout).trim(),
                String::from_utf8_lossy(&logs.stderr).trim()
            );
        }
        let cleanup = docker.remove(name).await;
        if let Exit::LaunchFailed(Some(error)) = exit
            && error.code == "docker_timeout"
        {
            return Err(Error::new(error.status, error.code, &error.message));
        }
        cleanup
    }

    fn fail_target(&self, attempt: &Value) {
        self.fail(
            attempt["id"].as_str().unwrap(),
            attempt["input_revision"].as_i64().unwrap(),
        );
    }

    fn is_running(&self, id: &str) -> bool {
        self.store
            .attempt(id)
            .is_ok_and(|entry| entry["state"] == "running")
    }

    fn fail(&self, id: &str, revision: i64) {
        if let Err(error) = self.store.finish(
            id,
            FinishAttempt {
                input_revision: revision,
                outcome: Outcome::Failed,
            },
        ) && error.code != "stale_attempt"
        {
            eprintln!("Could not record Agent failure: {}", error.message);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::contract::Checkpoint;
    use serde_json::json;
    use std::sync::atomic::{AtomicBool, Ordering};

    fn unused_docker() -> Docker {
        Docker {
            host: String::new(),
            daemon_id: String::new(),
            image: String::new(),
            source_agent_image: None,
            bundled_agent: false,
            owner: String::new(),
            user: None,
        }
    }

    fn start_fixture(store: &Store, sid: &str, revision: i64) -> Value {
        store
            .start_attempt(
                sid,
                crate::contract::StartAttempt {
                    expected_input_revision: revision,
                    base_preview_id: None,
                    goal: "Synthetic supervisor state fixture".into(),
                },
            )
            .unwrap()
    }

    fn inspect_fixture(id: &str, owner: &str, sid: &str, aid: &str) -> Value {
        json!({"Id": id, "Config": {"Labels": {
            OWNER_LABEL: owner, "io.marker.session": sid, "io.marker.attempt": aid,
        }}})
    }

    #[test]
    fn startup_settlement_is_durable_fenced_and_idempotent() {
        let directory = tempfile::tempdir().unwrap();
        let store = Store::open(directory.path().into()).unwrap();
        let sid = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        let attempt = start_fixture(&store, &sid, 0);
        let aid = attempt["id"].as_str().unwrap();
        let revision = attempt["input_revision"].as_i64().unwrap();
        let saved = json!({"accepted_step": "synthetic-checkpoint", "value": 4});
        store
            .checkpoint(
                aid,
                Checkpoint {
                    input_revision: revision,
                    checkpoint: saved.clone(),
                },
            )
            .unwrap();
        // Only a historical pointer/byte fixture; no CAD or snapshot validation
        // is claimed by this lifecycle unit test.
        let preview_id = uuid::Uuid::new_v4().to_string();
        {
            let conn = store.connection().unwrap();
            conn.execute(
                "INSERT INTO previews(id,session_id,attempt_id,input_revision,source_python,parameters,geometry_refs,stl,sha256) VALUES (?1,?2,?3,?4,'fixture','{}','[]',?5,'fixture')",
                rusqlite::params![preview_id, sid, aid, revision, b"frozen historical bytes".as_slice()],
            ).unwrap();
            conn.execute(
                "UPDATE sessions SET current_preview_id=?1 WHERE id=?2",
                rusqlite::params![preview_id, sid],
            )
            .unwrap();
        }
        let events = store.events(&sid, 0).unwrap();
        let containers: Vec<_> = ['a', 'b']
            .into_iter()
            .map(|ch| {
                let id = ch.to_string().repeat(64);
                inspected_owned_container(&id, "owner", &inspect_fixture(&id, "owner", &sid, aid))
                    .unwrap()
                    .unwrap()
            })
            .collect();
        assert_eq!(settle_interrupted_attempts(&store, &containers).unwrap(), 1);
        assert_eq!(settle_interrupted_attempts(&store, &containers).unwrap(), 0);
        let after = store.events(&sid, 0).unwrap();
        assert_eq!(&after[..events.len()], events.as_slice());
        assert_eq!(after.len(), events.len() + 1);
        assert_eq!(after.last().unwrap()["payload"]["outcome"], "failed");
        drop(store);

        let store = Store::open(directory.path().into()).unwrap();
        let session = store.session(&sid).unwrap();
        let failed = store.attempt(aid).unwrap();
        assert_eq!(session["state"], "idle");
        assert_eq!(session["input_revision"], revision);
        assert_eq!(session["current_attempt_id"], aid);
        assert_eq!(session["current_preview_id"], preview_id);
        assert_eq!(failed["state"], "failed");
        assert_eq!(failed["checkpoint"], saved);
        assert_eq!(failed["workspace_path"], attempt["workspace_path"]);
        assert_eq!(
            store
                .checkpoint(
                    aid,
                    Checkpoint {
                        input_revision: revision,
                        checkpoint: json!({"late": true}),
                    }
                )
                .unwrap_err()
                .code,
            "stale_attempt"
        );
        assert_eq!(settle_interrupted_attempts(&store, &containers).unwrap(), 0);
        assert_eq!(store.events(&sid, 0).unwrap(), after);
        let bytes: Vec<u8> = store
            .connection()
            .unwrap()
            .query_row(
                "SELECT stl FROM previews WHERE id=?1",
                [&preview_id],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(bytes, b"frozen historical bytes");
        let next = start_fixture(&store, &sid, revision);
        assert_eq!(next["input_revision"], revision + 1);
        assert_ne!(next["id"], aid);
        assert_ne!(next["workspace_path"], failed["workspace_path"]);
        assert_eq!(
            store.session(&sid).unwrap()["current_preview_id"],
            preview_id
        );
    }

    #[test]
    fn startup_requires_exact_owned_current_attempt_evidence() {
        let directory = tempfile::tempdir().unwrap();
        let store = Store::open(directory.path().into()).unwrap();
        let sid = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        let other = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        let old = start_fixture(&store, &sid, 0);
        let current = start_fixture(&store, &sid, 1);
        let manual = start_fixture(&store, &other, 0);
        let id = "c".repeat(64);
        let aid = current["id"].as_str().unwrap();
        assert!(
            inspected_owned_container(&id, "owner", &inspect_fixture(&id, "foreign", &sid, aid))
                .unwrap()
                .is_none()
        );
        let mut unlabelled = inspect_fixture(&id, "owner", &sid, aid);
        unlabelled["Config"]["Labels"]
            .as_object_mut()
            .unwrap()
            .remove("io.marker.attempt");
        let rows: Vec<_> = [
            inspect_fixture(&id, "owner", &other, aid),
            inspect_fixture(&id, "owner", &sid, old["id"].as_str().unwrap()),
            inspect_fixture(&id, "owner", "not-a-session-id", aid),
            unlabelled,
        ]
        .into_iter()
        .map(|row| {
            inspected_owned_container(&id, "owner", &row)
                .unwrap()
                .unwrap()
        })
        .collect();
        let before = store.events(&sid, 0).unwrap();
        assert_eq!(settle_interrupted_attempts(&store, &rows).unwrap(), 0);
        assert_eq!(store.attempt(aid).unwrap(), current);
        assert_eq!(
            store.attempt(manual["id"].as_str().unwrap()).unwrap(),
            manual
        );
        assert_eq!(store.events(&sid, 0).unwrap(), before);
        store
            .finish(
                aid,
                FinishAttempt {
                    input_revision: 2,
                    outcome: Outcome::Completed,
                },
            )
            .unwrap();
        let completed = store.attempt(aid).unwrap();
        let completed_events = store.events(&sid, 0).unwrap();
        let matching =
            inspected_owned_container(&id, "owner", &inspect_fixture(&id, "owner", &sid, aid))
                .unwrap()
                .unwrap();
        assert_eq!(settle_interrupted_attempts(&store, &[matching]).unwrap(), 0);
        assert_eq!(store.attempt(aid).unwrap(), completed);
        assert_eq!(store.events(&sid, 0).unwrap(), completed_events);
    }

    #[test]
    fn startup_cid_confirmation_rejects_short_ids_names_and_incomplete_inspection() {
        let id = "d".repeat(64);
        assert_eq!(container_ids(&format!("{id}\n")).unwrap(), vec![id.clone()]);
        assert!(container_ids(&id[..12]).is_err());
        assert!(confirm_cid_removed("marker-agent-example").is_err());
        assert!(confirm_cid_removed(&id).is_err());
        assert!(confirm_cid_removed("").is_ok());
        assert!(inspected_owned_container(&id, "owner", &json!({"Id": id, "Config": {}})).is_err());
        assert!(
            inspected_owned_container(
                &id,
                "owner",
                &json!({"Id": "other", "Config": {"Labels": null}})
            )
            .is_err()
        );
    }

    #[tokio::test]
    async fn cancellation_before_subscribe_is_observed() {
        let builds = AttemptBuilds::new("session", "attempt");
        builds.close().await;
        let mut receiver = builds.cancel.subscribe();
        timeout(Duration::from_millis(100), cancelled(&mut receiver))
            .await
            .expect("a previously closed scope must not wait for another change");
    }

    #[tokio::test]
    async fn closed_scope_rejects_registration_without_starting_work() {
        let builds = AttemptBuilds::new("session", "attempt");
        builds.close().await;
        let started = Arc::new(AtomicBool::new(false));
        let probe = started.clone();
        let result = builds
            .register("not-created".into(), async move {
                probe.store(true, Ordering::SeqCst);
                (Ok(Value::Null), Ok(()))
            })
            .await;
        assert_eq!(result.unwrap_err().code, "stale_attempt");
        assert!(!started.load(Ordering::SeqCst));
        assert!(builds.state.lock().await.jobs.is_empty());
    }

    #[tokio::test]
    async fn completed_cleanup_failure_is_retained_until_and_after_drain() {
        let builds = AttemptBuilds::new("session", "attempt");
        let response = builds
            .register("failed-remove".into(), async {
                (
                    Ok(Value::Null),
                    Err(cleanup_pending("remove was not confirmed")),
                )
            })
            .await
            .unwrap();
        assert_eq!(
            response.await.unwrap().unwrap_err().code,
            "agent_cleanup_pending"
        );
        builds.close().await;
        for _ in 0..2 {
            let error = builds.drain(Some(&unused_docker())).await.unwrap_err();
            assert_eq!(error.code, "agent_cleanup_pending");
            assert_eq!(error.message, "remove was not confirmed");
        }
    }

    #[tokio::test]
    async fn disconnected_response_does_not_drop_work_or_bypass_drain() {
        let builds = AttemptBuilds::new("session", "attempt");
        let (release, gate) = oneshot::channel();
        let finished = Arc::new(AtomicBool::new(false));
        let probe = finished.clone();
        let response = builds
            .register("pending-cleanup".into(), async move {
                gate.await.unwrap();
                probe.store(true, Ordering::SeqCst);
                (Ok(Value::Null), Ok(()))
            })
            .await
            .unwrap();
        drop(response);
        builds.close().await;
        let docker = unused_docker();
        let drain = builds.drain(Some(&docker));
        tokio::pin!(drain);
        assert!(
            timeout(Duration::from_millis(20), &mut drain)
                .await
                .is_err()
        );
        assert!(!finished.load(Ordering::SeqCst));
        release.send(()).unwrap();
        timeout(Duration::from_secs(1), drain)
            .await
            .unwrap()
            .unwrap();
        assert!(finished.load(Ordering::SeqCst));
    }

    fn user_stop_manager(
        store: Arc<Store>,
        sid: &str,
        attempt: Value,
    ) -> (
        Arc<AgentSupervisor>,
        watch::Receiver<Value>,
        mpsc::Receiver<ResumeRequest>,
    ) {
        let (target, latest) = watch::channel(attempt);
        let (resume, requests) = mpsc::channel(1);
        let (shutdown, _) = watch::channel(false);
        let docker = unused_docker();
        let manager = Arc::new(AgentSupervisor {
            _lock: File::create(store.root().join("unit-supervisor.lock")).unwrap(),
            runtime: Runtime::Desktop(docker, store.root().join("unused-sockets")),
            store: store.clone(),
            cad: None,
            sessions: Mutex::new(HashMap::from([(
                sid.to_owned(),
                ManagedSession {
                    _writer: store.managed_writers.hold(sid),
                    target,
                    resume,
                    blocked: false,
                    stopping: false,
                },
            )])),
            shutdown,
            changed: Notify::new(),
        });
        (manager, latest, requests)
    }

    #[tokio::test]
    async fn parameter_replay_does_not_replace_a_newer_managed_target() {
        let (_dir, store, sid, base) = crate::store::source_parameter_tests::declared_archive(true);
        let store = Arc::new(store);
        let request = json!({
            "submission_id": uuid::Uuid::new_v4().to_string(),
            "expected_input_revision": 1, "base_preview_id": base,
            "parameter": {"parameter_id":"opening_radius_mm","value":4.5},
        });
        let start = || serde_json::from_value(request.clone()).unwrap();
        let (_, initial) = crate::parameters::submit(&store, &sid, start(), |tx, edit| {
            let goal = store.parameter_edit_goal_in(tx, &sid, edit)?;
            store.start_attempt_in(tx, &sid, goal, false)
        })
        .unwrap();
        let aid = initial["id"].as_str().unwrap().to_owned();
        let (manager, mut latest, _requests) =
            user_stop_manager(store.clone(), &sid, initial.clone());
        let update = json!({
            "submission_id": uuid::Uuid::new_v4().to_string(), "input_revision": 2,
            "parameter": {"parameter_id":"opening_radius_mm","value":4.75},
        });
        let correct = || serde_json::from_value(update.clone()).unwrap();
        let (created, next) = manager
            .submit_parameter_correction(aid.clone(), correct())
            .await
            .unwrap();
        assert!(created);
        assert_eq!(*latest.borrow_and_update(), next);
        assert_eq!(next["submission_id"], update["submission_id"]);
        assert_eq!(store.attempt(&aid).unwrap()["state"], "superseded");
        let events = store.events(&sid, 0).unwrap();
        assert_eq!(
            manager
                .clone()
                .start_parameters(sid.clone(), start())
                .await
                .unwrap(),
            (false, initial)
        );
        assert_eq!(
            manager
                .submit_parameter_correction(aid.clone(), correct())
                .await
                .unwrap(),
            (false, next.clone())
        );
        assert!(!latest.has_changed().unwrap());
        let mut conflict = update.clone();
        conflict["submission_id"] = request["submission_id"].clone();
        let error = manager
            .submit_parameter_correction(aid.clone(), serde_json::from_value(conflict).unwrap())
            .await
            .unwrap_err();
        assert_eq!(error.code, "submission_conflict");
        assert_eq!(store.events(&sid, 0).unwrap(), events);

        let id = next["id"].as_str().unwrap();
        store
            .checkpoint(
                id,
                Checkpoint {
                    input_revision: 3,
                    checkpoint: json!({"test":"saved"}),
                },
            )
            .unwrap();
        let resumed = store
            .resume_attempt(id, ResumeAttempt { input_revision: 3 })
            .unwrap();
        assert_eq!(resumed["submission_id"], update["submission_id"]);
        assert_eq!(
            resumed["acceptance_event"]["payload"]["previous_attempt_id"],
            id
        );
        assert_eq!(
            manager
                .submit_parameter_correction(aid, correct())
                .await
                .unwrap(),
            (false, next)
        );
        assert_eq!(
            store.session(&sid).unwrap()["current_attempt_id"],
            resumed["id"]
        );
        assert!(!latest.has_changed().unwrap());
    }

    #[tokio::test]
    async fn user_stop_blocks_new_work_until_cleanup_and_replay_leaves_successor() {
        let data = tempfile::tempdir().unwrap();
        let store = Arc::new(Store::open(data.path().into()).unwrap());
        let sid = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        let other = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        let active = start_fixture(&store, &sid, 0);
        let other_attempt = start_fixture(&store, &other, 0);
        let aid = active["id"].as_str().unwrap();
        let (manager, latest, requests) = user_stop_manager(store.clone(), &sid, active.clone());
        let stopped = manager.stop_attempt(&sid, aid, 1).await.unwrap();
        assert_eq!(stopped["cleanup"], "pending");
        let error = manager
            .check_start(&*manager.sessions.lock().await, &sid)
            .unwrap_err();
        assert_eq!(error.code, "agent_busy");
        assert!(
            crate::conversation::list(&store, &sid, 0)
                .unwrap()
                .is_empty()
        );
        assert_eq!(store.session(&sid).unwrap()["current_attempt_id"], aid);
        assert_eq!(
            store
                .attempt(other_attempt["id"].as_str().unwrap())
                .unwrap(),
            other_attempt
        );
        // This target was stopped before launch: the supervisor must settle its
        // receipt without invoking Docker, rather than leaving it pending.
        manager.supervise(&sid, latest, requests, None).await;
        let cleaned = manager.stop_attempt(&sid, aid, 1).await.unwrap();
        assert_eq!(cleaned["cleanup"], "cleaned");
        let next = start_fixture(&store, &sid, 1);
        let (target, _) = watch::channel(next.clone());
        let (resume, _) = mpsc::channel(1);
        manager.sessions.lock().await.insert(
            sid.clone(),
            ManagedSession {
                _writer: store.managed_writers.hold(&sid),
                target,
                resume,
                blocked: false,
                stopping: false,
            },
        );
        assert_eq!(manager.stop_attempt(&sid, aid, 1).await.unwrap(), cleaned);
        assert!(!manager.sessions.lock().await[&sid].stopping);
        assert_eq!(store.attempt(next["id"].as_str().unwrap()).unwrap(), next);
    }

    #[tokio::test]
    async fn user_stop_without_session_ownership_never_fences_another_attempt() {
        let data = tempfile::tempdir().unwrap();
        let store = Arc::new(Store::open(data.path().into()).unwrap());
        let sid = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        let other = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        let active = start_fixture(&store, &sid, 0);
        let aid = active["id"].as_str().unwrap();
        let (manager, _, _) = user_stop_manager(store.clone(), &sid, active.clone());
        assert_eq!(
            manager.stop_attempt(&other, aid, 1).await.unwrap_err().code,
            "invalid_reference"
        );
        assert_eq!(
            manager.stop_attempt(&sid, aid, 2).await.unwrap_err().code,
            "stale_attempt"
        );
        manager.sessions.lock().await.clear();
        assert_eq!(
            manager.stop_attempt(&sid, aid, 1).await.unwrap_err().code,
            "agent_not_managed"
        );
        assert_eq!(store.attempt(aid).unwrap(), active);
    }

    #[tokio::test]
    async fn stop_recovery_rejects_unknown_daemon_or_scope_evidence() {
        let directory = tempfile::tempdir().unwrap();
        let store = Store::open(directory.path().into()).unwrap();
        let sid = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        let attempt = start_fixture(&store, &sid, 0);
        let aid = attempt["id"].as_str().unwrap();
        let receipt = store.request_stop(&sid, aid, 1).unwrap();
        let mut docker = unused_docker();
        // No seal means no Docker lookup and no inference from an empty list.
        assert!(
            !docker
                .recover_sealed_stop(&store, &receipt, &[])
                .await
                .unwrap()
        );
        let owner = format!(
            "{:x}",
            Sha256::digest(store.root().as_os_str().as_encoded_bytes())
        );
        let cid = "a".repeat(64);
        store
            .record_stop_recovery_ready(aid, &owner, &cid, "original-daemon")
            .unwrap();
        docker.owner = format!("{OWNER_LABEL}={owner}");
        docker.daemon_id = "different-daemon".into();
        assert!(
            !docker
                .recover_sealed_stop(&store, &receipt, &[])
                .await
                .unwrap()
        );
        docker.daemon_id = "original-daemon".into();
        for observed in [
            OwnedContainer {
                id: cid.clone(),
                session_id: Some("wrong-session".into()),
                attempt_id: Some(aid.into()),
            },
            OwnedContainer {
                id: cid.clone(),
                session_id: Some(sid.clone()),
                attempt_id: None,
            },
            OwnedContainer {
                id: "b".repeat(64),
                session_id: Some(sid.clone()),
                attempt_id: Some(aid.into()),
            },
        ] {
            assert!(
                !docker
                    .recover_sealed_stop(&store, &receipt, &[observed])
                    .await
                    .unwrap()
            );
        }
        assert_eq!(store.stop_receipt(&sid, aid, 1).unwrap(), Some(receipt));
        assert_eq!(store.session(&sid).unwrap()["current_attempt_id"], aid);
    }
}
