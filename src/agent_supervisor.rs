//! Single-host lifecycle of managed CAD Agent containers.
use crate::{
    api::agent_socket_router,
    cad_review::CadWorker,
    contract::{
        CorrectParameterEdit, CorrectRecessEdit, FinishAttempt, Outcome, RecessGoal, ResumeAttempt,
        StartAttempt,
    },
    store::{Error, Result, Store},
};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    fs::{self, File, OpenOptions},
    os::unix::fs::{FileTypeExt, MetadataExt, PermissionsExt},
    path::{Path, PathBuf},
    sync::Arc,
    time::Duration,
};
use tokio::{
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

struct Docker {
    host: String,
    image: String,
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

    async fn launch(&self, name: &str, attempt: &Value, socket: &Path) -> Result<()> {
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
        self.bounded(
            DOCKER_LAUNCH_TIMEOUT,
            &[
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
                &self.image,
                "--attempt",
                id,
                "--api",
                "http://localhost",
                "--api-socket",
                CONTAINER_SOCKET,
                "--workspace",
                "/work",
            ],
        )
        .await?;
        Ok(())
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
    ) -> Result<Self> {
        let id = attempt["id"].as_str().unwrap();
        let base = attempt["base_preview_id"].as_str().unwrap();
        let path = directory.join(format!("{id}.sock"));
        let listener = UnixListener::bind(&path)?;
        if let Err(error) = fs::set_permissions(&path, fs::Permissions::from_mode(0o600)) {
            let _ = fs::remove_file(&path);
            return Err(error.into());
        }
        let router = agent_socket_router(store, cad, id, base);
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

enum ReplacementInput {
    Resume(ResumeAttempt),
    Correct(CorrectRecessEdit),
    CorrectParameters(CorrectParameterEdit),
}

struct Replacement {
    attempt_id: String,
    input: ReplacementInput,
    response: oneshot::Sender<Result<Value>>,
}

enum Exit {
    Stopped,
    Unplanned(Option<String>),
    Replace(Value, Option<oneshot::Sender<Result<Value>>>),
}

pub struct AgentSupervisor {
    store: Arc<Store>,
    cad: Option<Arc<CadWorker>>,
    scripted_replay: bool,
    docker: Docker,
    socket_dir: PathBuf,
    _lock: File,
    sessions: Mutex<HashMap<String, mpsc::Sender<Replacement>>>,
    shutdown: watch::Sender<bool>,
    changed: Notify,
}

impl AgentSupervisor {
    pub(crate) fn scripted_replay(&self) -> bool {
        self.scripted_replay
    }

    pub(crate) fn cad_worker(&self) -> Option<Arc<CadWorker>> {
        self.cad.clone()
    }

    pub async fn open(
        store: Arc<Store>,
        socket: PathBuf,
        image: String,
        check_mounts: bool,
        cad_python: Option<PathBuf>,
        scripted_replay: bool,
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
            image,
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
        docker.image = docker
            .call(&["image", "inspect", "--format", "{{.Id}}", &docker.image])
            .await?;
        let owner_filter = format!("label={}", docker.owner);
        let orphans = docker
            .call(&[
                "container",
                "ls",
                "--all",
                "--format",
                "{{.Names}}",
                "--filter",
                &owner_filter,
            ])
            .await?;
        for name in orphans.lines() {
            docker.remove(name).await?;
        }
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
        let (shutdown, _) = watch::channel(false);
        Ok(Arc::new(Self {
            store,
            cad: cad_python.map(CadWorker::new).map(Arc::new),
            scripted_replay,
            docker,
            socket_dir,
            _lock: lock,
            sessions: Mutex::new(HashMap::new()),
            shutdown,
            changed: Notify::new(),
        }))
    }

    pub async fn start(self: Arc<Self>, sid: String, input: StartAttempt) -> Result<Value> {
        if RecessGoal::scripted(&input.goal).is_some() && !self.scripted_replay {
            return Err(Error::invalid("Scripted replay is disabled"));
        }
        if input.base_preview_id.is_none() {
            return Err(Error::new(
                422,
                "bad_input",
                "Managed CAD requires a base preview",
            ));
        }
        let mut sessions = self.sessions.lock().await;
        if *self.shutdown.borrow() || sessions.contains_key(&sid) {
            return Err(Error::new(
                409,
                "agent_busy",
                "A managed Agent already owns this session or is being cleaned up",
            ));
        }
        let attempt = self.store.start_attempt(&sid, input)?;
        let (sender, requests) = mpsc::channel(1);
        sessions.insert(sid.clone(), sender);
        drop(sessions);
        let initial = attempt.clone();
        tokio::spawn(async move {
            if self.supervise(initial, requests).await {
                self.sessions.lock().await.remove(&sid);
                self.changed.notify_one();
            }
        });
        Ok(attempt)
    }

    pub async fn replace(&self, attempt_id: String, input: ResumeAttempt) -> Result<Value> {
        self.request_replacement(attempt_id, ReplacementInput::Resume(input))
            .await
    }

    pub async fn correct(&self, attempt_id: String, input: CorrectRecessEdit) -> Result<Value> {
        self.request_replacement(attempt_id, ReplacementInput::Correct(input))
            .await
    }

    pub async fn correct_parameters(
        &self,
        attempt_id: String,
        input: CorrectParameterEdit,
    ) -> Result<Value> {
        self.request_replacement(attempt_id, ReplacementInput::CorrectParameters(input))
            .await
    }

    async fn request_replacement(
        &self,
        attempt_id: String,
        input: ReplacementInput,
    ) -> Result<Value> {
        let attempt = self.store.attempt(&attempt_id)?;
        if attempt["state"] != "running" {
            return Err(Error::new(
                409,
                "stale_attempt",
                "Attempt is no longer running",
            ));
        }
        let sessions = self.sessions.lock().await;
        let sender = sessions
            .get(attempt["session_id"].as_str().unwrap())
            .ok_or_else(|| {
                Error::new(
                    409,
                    "agent_not_managed",
                    "No managed Agent owns this session",
                )
            })?;
        let (response, receiver) = oneshot::channel();
        sender
            .try_send(Replacement {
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

    pub async fn stop(&self) {
        self.shutdown.send_replace(true);
        if timeout(DOCKER_TIMEOUT + DOCKER_TIMEOUT, async {
            loop {
                let notice = self.changed.notified();
                if self.sessions.lock().await.is_empty() {
                    break;
                }
                notice.await;
            }
        })
        .await
        .is_err()
        {
            eprintln!("Some managed Agent containers require cleanup on API restart");
        }
    }

    async fn supervise(
        &self,
        mut attempt: Value,
        mut requests: mpsc::Receiver<Replacement>,
    ) -> bool {
        let mut retried = false;
        let mut shutdown = self.shutdown.subscribe();
        loop {
            let id = attempt["id"].as_str().unwrap();
            let revision = attempt["input_revision"].as_i64().unwrap();
            if *shutdown.borrow() {
                self.fail(id, revision);
                return true;
            }
            if !self.is_running(id) {
                return true;
            }
            let name = format!("marker-agent-{id}");
            let socket = match AgentSocket::bind(
                self.store.clone(),
                self.cad_worker(),
                &self.socket_dir,
                &attempt,
            ) {
                Ok(socket) => socket,
                Err(error) => {
                    eprintln!("Could not bind Agent socket: {}", error.message);
                    self.fail(id, revision);
                    return true;
                }
            };
            if let Err(error) = self.docker.launch(&name, &attempt, &socket.path).await {
                eprintln!("Could not launch managed Agent: {}", error.message);
                self.fail(id, revision);
                let removed = self.docker.remove(&name).await.is_ok();
                // A timed-out create can still be in flight inside the daemon.
                // Keep the slot fenced until startup can reconcile owned containers.
                return removed && error.code != "docker_timeout";
            }

            let wait_args = ["wait", &name];
            let wait = self.docker.output(&wait_args);
            tokio::pin!(wait);
            let mut poll = interval(Duration::from_millis(500));
            let exit = loop {
                tokio::select! {
                    biased;
                    _ = shutdown.changed() => break Exit::Stopped,
                    Some(request) = requests.recv() => {
                        if request.attempt_id != id {
                            let _ = request.response.send(Err(Error::new(409, "stale_attempt", "Attempt no longer owns the Agent")));
                            continue;
                        }
                        // Install the fence before terminating any process. A queued
                        // upload can complete only if it won this transaction race.
                        let eager_receipt = matches!(request.input, ReplacementInput::Correct(_));
                        let replacement = match request.input {
                            ReplacementInput::Resume(input) => self.store.resume_attempt(id, input),
                            ReplacementInput::Correct(input) => self.store.correct_recess_edit(id, input),
                            ReplacementInput::CorrectParameters(input) => self.store.correct_parameter_edit(id, input),
                        };
                        match replacement {
                            Ok(next) if eager_receipt => {
                                let _ = request.response.send(Ok(next.clone()));
                                break Exit::Replace(next, None);
                            }
                            Ok(next) => break Exit::Replace(next, Some(request.response)),
                            Err(error) => { let _ = request.response.send(Err(error)); }
                        }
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
            };
            drop(socket);
            let (next, response, failure_code) = match exit {
                Exit::Stopped => (None, None, None),
                Exit::Replace(next, response) => {
                    retried = false;
                    (Some(next), response, None)
                }
                Exit::Unplanned(code) => {
                    let mut next = None;
                    if !*shutdown.borrow() && self.is_running(id) {
                        if !retried {
                            // Fence the old attempt as soon as its exit is seen.
                            // Launch stays deferred until removal is confirmed.
                            next = self
                                .store
                                .resume_attempt(
                                    id,
                                    ResumeAttempt {
                                        input_revision: revision,
                                    },
                                )
                                .ok();
                        }
                        if next.is_some() {
                            retried = true;
                        } else {
                            self.fail(id, revision);
                        }
                    }
                    (next, None, code)
                }
            };
            if let Some(code) = failure_code
                && let Ok(Ok(logs)) = timeout(
                    Duration::from_secs(5),
                    self.docker
                        .command(&["logs", "--tail", "10", &name])
                        .output(),
                )
                .await
            {
                eprintln!(
                    "Agent {id} exited {code}: {} {}",
                    String::from_utf8_lossy(&logs.stdout).trim(),
                    String::from_utf8_lossy(&logs.stderr).trim()
                );
            }
            if let Err(error) = self.docker.remove(&name).await {
                let failed = next.as_ref().unwrap_or(&attempt);
                self.fail(
                    failed["id"].as_str().unwrap(),
                    failed["input_revision"].as_i64().unwrap(),
                );
                if let Some(response) = response {
                    let _ = response.send(Err(error));
                }
                eprintln!(
                    "Managed container {name} needs cleanup. Blocking this session until restart."
                );
                return false;
            }
            let Some(next) = next else {
                if *shutdown.borrow() {
                    self.fail(id, revision);
                }
                return true;
            };
            if let Some(response) = response {
                let _ = response.send(Ok(next.clone()));
            }
            attempt = next;
        }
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
