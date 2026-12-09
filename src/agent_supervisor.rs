//! Single-host lifecycle of managed CAD Agent containers.
use crate::{
    api::agent_socket_router,
    cad_review::CadWorker,
    contract::{
        CorrectParameterEdit, CorrectRecessEdit, FinishAttempt, Outcome, PreviewInput, RecessGoal,
        ResumeAttempt, SnapshotInput, StartAttempt,
    },
    source_edit::{BuildJob, BuildSource, is_source_goal},
    source_project::ProjectGoal,
    store::{Error, Result, Store},
};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    fs::{self, File, OpenOptions},
    os::unix::fs::{FileTypeExt, MetadataExt, PermissionsExt},
    path::{Path, PathBuf},
    process::Stdio,
    sync::Arc,
    time::Duration,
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

struct Docker {
    host: String,
    image: String,
    source_agent_image: Option<String>,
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
        let image = if is_source_goal(attempt["goal"].as_str().unwrap()) {
            self.source_agent_image.as_ref().unwrap_or(&self.image)
        } else {
            &self.image
        };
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
                image,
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

    async fn build_source(&self, job: &BuildJob) -> Result<SnapshotInput> {
        let input = serde_json::to_vec(job)?;
        let name = format!("marker-cad-source-{}", uuid::Uuid::new_v4());
        let result = async {
            self.call(&[
                "create",
                "--name",
                &name,
                "--label",
                &self.owner,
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
            .await?;
            let outcome = timeout(Duration::from_secs(70), async {
                let mut child = self
                    .command(&["start", "--attach", "--interactive", &name])
                    .stdin(Stdio::piped())
                    .stdout(Stdio::piped())
                    .stderr(Stdio::null())
                    .spawn()?;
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
            })
            .await;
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
            serde_json::from_slice(&bytes).map_err(|_| {
                Error::new(
                    422,
                    "source_build_failed",
                    "CAD runner output was not a snapshot",
                )
            })
        }
        .await;
        self.remove(&name).await?;
        result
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
        source_runner: Option<Arc<AgentSupervisor>>,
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

enum Exit {
    Stopped,
    Revised,
    LaunchFailed(Option<Error>),
    Unplanned(Option<String>),
    Resumed(Value, oneshot::Sender<Result<Value>>),
}

struct ManagedSession {
    // The receipt is already committed when it is published here. Docker only
    // reconciles the latest target, which may change during launch or cleanup.
    target: watch::Sender<Value>,
    resume: mpsc::Sender<ResumeRequest>,
    blocked: bool,
}

pub struct AgentSupervisor {
    store: Arc<Store>,
    cad: Option<Arc<CadWorker>>,
    scripted_replay: bool,
    docker: Docker,
    socket_dir: PathBuf,
    _lock: File,
    sessions: Mutex<HashMap<String, ManagedSession>>,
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
        source_agent_image: Option<String>,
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
            source_agent_image: None,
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
        if let Some(image) = source_agent_image {
            docker.source_agent_image = Some(
                docker
                    .call(&["image", "inspect", "--format", "{{.Id}}", &image])
                    .await?,
            );
        }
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
        if (RecessGoal::scripted(&input.goal).is_some() || is_source_goal(&input.goal))
            && !self.scripted_replay
        {
            return Err(Error::invalid("Scripted replay is disabled"));
        }
        if input.base_preview_id.is_none() && ProjectGoal::read(&input.goal).is_none() {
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
        let (resume, requests) = mpsc::channel(1);
        let (target, latest) = watch::channel(attempt.clone());
        sessions.insert(
            sid.clone(),
            ManagedSession {
                target,
                resume,
                blocked: false,
            },
        );
        drop(sessions);
        tokio::spawn(async move { self.supervise(&sid, latest, requests).await });
        Ok(attempt)
    }

    pub(crate) async fn build_source(&self, id: String, input: BuildSource) -> Result<Value> {
        use base64::{Engine, engine::general_purpose::STANDARD};
        let revision = input.input_revision;
        let attempt = id.clone();
        let store = self.store.clone();
        let job = crate::api::run(store, move |s| s.source_build_job(&attempt, input)).await?;
        let snapshot = self.docker.build_source(&job).await?;
        if snapshot.source_files.len() != job.files.len() + 1
            || !snapshot.source_files.contains_key("inventory.json")
            || job
                .files
                .iter()
                .any(|(name, text)| snapshot.source_files.get(name) != Some(&STANDARD.encode(text)))
        {
            return Err(Error::invalid(
                "CAD runner did not return the exact edited source",
            ));
        }
        crate::api::run(self.store.clone(), move |s| {
            s.archive_preview(
                &id,
                PreviewInput {
                    input_revision: revision,
                    snapshot,
                    complete: true,
                },
                true,
            )
        })
        .await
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

    pub async fn correct(&self, attempt_id: String, input: CorrectRecessEdit) -> Result<Value> {
        self.accept_correction(&attempt_id, |store, id| {
            store.correct_recess_edit(id, input)
        })
        .await
    }

    pub async fn correct_parameters(
        &self,
        attempt_id: String,
        input: CorrectParameterEdit,
    ) -> Result<Value> {
        self.accept_correction(&attempt_id, |store, id| {
            store.correct_parameter_edit(id, input)
        })
        .await
    }

    async fn accept_correction(
        &self,
        id: &str,
        commit: impl FnOnce(&Store, &str) -> Result<Value>,
    ) -> Result<Value> {
        let attempt = self.running_attempt(id)?;
        let sessions = self.sessions.lock().await;
        let slot = self.ready_session(&sessions, attempt["session_id"].as_str().unwrap(), id)?;
        // The Store transaction fences the previous revision before this
        // receipt is returned, even if Docker has not finished its first run.
        let receipt = commit(&self.store, id)?;
        slot.target.send_replace(receipt.clone());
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
        if slot.blocked || *self.shutdown.borrow() {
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
            for slot in self.sessions.lock().await.values() {
                self.fail_target(&slot.target.borrow());
            }
            eprintln!("Some managed Agent containers require cleanup on API restart");
        }
    }

    async fn supervise(
        self: &Arc<Self>,
        sid: &str,
        mut latest: watch::Receiver<Value>,
        mut requests: mpsc::Receiver<ResumeRequest>,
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
                    sessions.remove(sid);
                    self.changed.notify_one();
                    return;
                }
                attempt
            };
            let id = attempt["id"].as_str().unwrap();
            let name = format!("marker-agent-{id}");
            let exit = self
                .run_agent(
                    sid,
                    &attempt,
                    &name,
                    &mut latest,
                    &mut requests,
                    &mut shutdown,
                )
                .await;
            if matches!(exit, Exit::Unplanned(_) | Exit::LaunchFailed(_)) {
                let sessions = self.sessions.lock().await;
                let slot = &sessions[sid];
                if slot.target.borrow()["id"] == id && self.is_running(id) {
                    // Fence an exited Agent as soon as its exit is seen. A
                    // concurrent correction may already have fenced this ID.
                    if matches!(exit, Exit::Unplanned(_))
                        && !*shutdown.borrow()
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
            let cleanup = self.clean_agent(&name, &exit).await;
            let resume_reply = match exit {
                Exit::Resumed(next, response) => Some((next, response)),
                _ => None,
            };

            // Admission and retiring or blocking a session share this lock.
            // A correction committed during cleanup must be run or failed, never lost.
            let mut sessions = self.sessions.lock().await;
            let slot = sessions.get_mut(sid).unwrap();
            let desired = slot.target.borrow().clone();
            if let Err(error) = cleanup {
                self.fail_target(&desired);
                slot.blocked = true;
                if let Some((_, response)) = resume_reply {
                    let _ = response.send(Err(error));
                }
                eprintln!(
                    "Managed container {name} needs cleanup. Blocking this session until restart."
                );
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
        sid: &str,
        attempt: &Value,
        name: &str,
        latest: &mut watch::Receiver<Value>,
        requests: &mut mpsc::Receiver<ResumeRequest>,
        shutdown: &mut watch::Receiver<bool>,
    ) -> Exit {
        let id = attempt["id"].as_str().unwrap();
        let socket = match AgentSocket::bind(
            self.store.clone(),
            self.cad_worker(),
            &self.socket_dir,
            attempt,
            (self.scripted_replay && is_source_goal(attempt["goal"].as_str().unwrap()))
                .then(|| self.clone()),
        ) {
            Ok(socket) => socket,
            Err(error) => {
                eprintln!("Could not bind Agent socket: {}", error.message);
                return Exit::LaunchFailed(None);
            }
        };
        // Do not cancel Docker run when the target changes. The daemon may
        // still be creating this name. Wait for the outcome before removal.
        if let Err(error) = self.docker.launch(name, attempt, &socket.path).await {
            eprintln!("Could not launch managed Agent: {}", error.message);
            return Exit::LaunchFailed(Some(error));
        }

        let wait_args = ["wait", name];
        let wait = self.docker.output(&wait_args);
        tokio::pin!(wait);
        let mut poll = interval(Duration::from_millis(500));
        loop {
            tokio::select! {
                biased;
                _ = shutdown.changed() => break Exit::Stopped,
                _ = latest.changed() => break Exit::Revised,
                Some(request) = requests.recv() => {
                    if request.attempt_id != id {
                        let _ = request.response.send(Err(Error::new(409, "stale_attempt", "Attempt no longer owns the Agent")));
                        continue;
                    }
                    let resumed = {
                        let sessions = self.sessions.lock().await;
                        self.ready_session(&sessions, sid, &request.attempt_id).and_then(|slot| {
                            let next = self.store.resume_attempt(&request.attempt_id, request.input)?;
                            slot.target.send_replace(next.clone());
                            Ok(next)
                        })
                    };
                    match resumed {
                        Ok(next) => break Exit::Resumed(next, request.response),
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
        }
    }

    async fn clean_agent(&self, name: &str, exit: &Exit) -> Result<()> {
        if matches!(exit, Exit::LaunchFailed(None)) {
            return Ok(());
        }
        if let Exit::Unplanned(Some(code)) = exit
            && let Ok(Ok(logs)) = timeout(
                Duration::from_secs(5),
                self.docker
                    .command(&["logs", "--tail", "10", name])
                    .output(),
            )
            .await
        {
            eprintln!(
                "{name} exited {code}: {} {}",
                String::from_utf8_lossy(&logs.stdout).trim(),
                String::from_utf8_lossy(&logs.stderr).trim()
            );
        }
        let cleanup = self.docker.remove(name).await;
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
