//! Shared API side of a project-scoped Agent. The scheduler cannot read the
//! store, and the trusted Worker cannot open the scheduler socket.
use super::*;
use crate::project_runtime::{Operation, ProjectRuntime, Scope};

pub(super) enum Runtime {
    Desktop(Docker, PathBuf),
    Projects(ProjectRuntime),
}

impl Runtime {
    pub(super) fn bind(&self, store: &Store, sid: &str, id: &str) -> Result<Option<Scope>> {
        match self {
            Self::Desktop(..) => Ok(None),
            Self::Projects(runtime) => runtime.scope(store, sid, id).map(Some),
        }
    }

    pub(super) async fn build_source(
        &self,
        job: &(impl serde::Serialize + Sync),
        name: &str,
        builds: &AttemptBuilds,
        mut cancel: watch::Receiver<bool>,
    ) -> (Result<SnapshotInput>, Result<()>, CadRunnerObservation) {
        if let Self::Desktop(docker, _) = self {
            return docker.build_source(job, name, builds, cancel).await;
        }
        let mut trace = CadRunnerObservation::default();
        let Some(scope) = &builds.project else {
            return (Err(Error::missing()), Ok(()), trace);
        };
        let start = Instant::now();
        let work = async {
            let mut input = serde_json::to_vec(job)?;
            input.push(b'\n');
            let mut pipe = scope.connect(Operation::Build).await?;
            trace.status = "start_requested";
            // The manager acknowledges creation first, then allows 90s
            // to run and 90s to dispose of the container before replying.
            timeout(Duration::from_secs(195), async {
                pipe.write_all(&input).await?;
                let mut bytes = Vec::new();
                let mut output = pipe.take(12 * 1024 * 1024 + 1);
                output.read_to_end(&mut bytes).await?;
                if output.limit() == 0 || bytes.is_empty() {
                    return Err(Error::new(
                        422,
                        "source_build_failed",
                        "隔离 CAD 进程没有返回有效结果。",
                    ));
                }
                trace.decode(&bytes)
            })
            .await
            .map_err(|_| Error::new(422, "source_build_timeout", "CAD 构建超时。"))?
        };
        let result = tokio::select! {
            biased;
            _=cancelled(&mut cancel)=> Err(cancelled_build()),
            result=work=>result,
        };
        trace.elapsed_ms = Some(start.elapsed().as_millis() as u64);
        trace.returned(&result);
        // A successful response is sent only after disposal. Interrupted
        // calls still need a positive barrier before a repair or a new turn.
        let cleanup = if result.is_err() {
            scope.settle().await
        } else {
            Ok(())
        };
        (result, cleanup, trace)
    }
}

impl AgentSupervisor {
    // A dialogue can be interrupted before a worker container even exists.
    // Both runtimes hold their API lock and settle their owned runners first.
    // Never adopt a remote queue job or repeat a provider call on startup.
    pub(super) fn fence_interrupted_dialogues(store: &Store) -> Result<()> {
        let interrupted = {
            let db = store.connection()?;
            let mut query=db.prepare("SELECT a.id,a.input_revision FROM attempts a
             JOIN sessions s ON s.current_attempt_id=a.id
             WHERE a.state='running' AND s.state='running' AND a.input_revision=s.input_revision AND a.session_id=s.id
               AND (EXISTS(SELECT 1 FROM conversation_source_inputs i WHERE i.attempt_id=a.id)
                    OR CASE WHEN json_valid(a.goal) THEN json_type(a.goal,'$.parameter')='object' ELSE 0 END)
               AND NOT EXISTS(SELECT 1 FROM remote_worker_jobs j WHERE j.attempt_id=a.id)")?;
            query
                .query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))?
                .collect::<std::result::Result<Vec<_>, _>>()?
        };
        for (aid, input_revision) in interrupted {
            store.finish(
                &aid,
                FinishAttempt {
                    input_revision,
                    outcome: Outcome::Failed,
                },
            )?;
        }
        Ok(())
    }

    /// A failed manager acknowledgement is not proof of a leaked runner.
    /// Retain the exact writer and recheck only its settlement, never its job.
    pub(super) async fn settle_project(
        &self,
        builds: &AttemptBuilds,
        shutdown: &mut watch::Receiver<bool>,
    ) -> Result<()> {
        let drained = builds.drain(None).await;
        let scope = builds.project.as_ref().ok_or_else(Error::missing)?;
        // Only a lost project settle acknowledgement can be superseded by a
        // later one. Local task panics and unrelated errors stay fail-closed.
        if let Err(error) = drained
            && error.code != "project_worker_unavailable"
        {
            return Err(error);
        }
        let mut delay = 1;
        loop {
            match scope.settle().await {
                Ok(()) => return Ok(()),
                Err(error) => {
                    if *shutdown.borrow() {
                        return Err(error);
                    }
                    self.store
                        .record_stop_cleanup(&builds.attempt_id, "blocked")?;
                    tokio::select! {
                        _ = shutdown.changed() => return Err(error),
                        _ = tokio::time::sleep(Duration::from_secs(delay)) => {}
                    }
                    delay = (delay * 2).min(15);
                }
            }
        }
    }

    pub(crate) fn project_runtime(&self) -> Option<&ProjectRuntime> {
        match &self.runtime {
            Runtime::Desktop(..) => None,
            Runtime::Projects(runtime) => Some(runtime),
        }
    }

    /// Compose holds exactly one API writer lock for both project sessions
    /// and the independent read-only STEP queue.
    pub async fn open_projects(
        store: Arc<Store>,
        socket: PathBuf,
        cad_python: PathBuf,
    ) -> Result<Arc<Self>> {
        let lock = store.start_single_worker()?;
        let projects = ProjectRuntime::open(socket).await?;
        Self::fence_interrupted_dialogues(&store)?;
        for receipt in store.unsettled_stops()? {
            store.record_stop_cleanup(
                receipt["attempt_id"].as_str().ok_or_else(Error::missing)?,
                "cleaned",
            )?;
        }
        let (shutdown, _) = watch::channel(false);
        Ok(Arc::new(Self {
            store,
            cad: Some(Arc::new(CadWorker::new(cad_python))),
            runtime: Runtime::Projects(projects),
            _lock: lock,
            sessions: Mutex::new(HashMap::new()),
            shutdown,
            changed: Notify::new(),
        }))
    }

    pub(super) async fn stage_project(
        self: &Arc<Self>,
        attempt: &Value,
        builds: Arc<AttemptBuilds>,
    ) -> Result<Value> {
        let scope = builds.project.as_ref().ok_or_else(Error::missing)?;
        let pipe = scope.connect(Operation::Stage).await?;
        let input = crate::project_stage::stage(self.store.clone(), attempt, pipe).await?;
        let id = builds.attempt_id.clone();
        self.clone().build_source(builds, id, input).await
    }
}
