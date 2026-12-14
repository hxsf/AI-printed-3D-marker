//! One supervised Python interpreter per API. Only the imported CAD code
//! is reused. Each section still verifies and opens a fresh private snapshot.
use super::{DEADLINE, Job, Result, Value, launch_error, query_timeout, worker_error};
use std::{path::Path, process::Stdio, sync::Arc, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    process::{ChildStdin, ChildStdout},
    sync::Mutex,
    time::timeout,
};
use uuid::Uuid;

const MAX_SECTIONS: usize = 128;
const SECTION_IDLE: Duration = Duration::from_secs(60);

#[derive(Default)]
pub(super) struct Lane {
    idle: Arc<Mutex<Option<IdleSection>>>,
}

impl Lane {
    pub(super) async fn run(&self, job: Job, python: &Path) -> Result<Value> {
        // No queue behind a slow/stale section. A concurrent second request
        // keeps its existing one-shot path and the same two-slot admission cap.
        if let Ok(mut slot) = self.idle.try_lock()
            && let Some(frame) = SectionFrame::new(&job)?
        {
            // Take ownership across awaits. Cancellation, bad framing or invalid
            // output drops the child instead of returning it to the next caller.
            let mut worker = SectionProcess::acquire(slot.take(), python)?;
            timeout(DEADLINE, worker.exchange(frame))
                .await
                .map_err(|_| query_timeout())?
                .map_err(|_| worker_error())?;
            let result = job.complete(true).await?;
            worker.completed += 1;
            if worker.completed < MAX_SECTIONS {
                *slot = Some(IdleSection::park(worker, &self.idle));
            }
            return Ok(result);
        }
        job.once(python).await
    }
}

struct SectionFrame {
    request: Vec<u8>,
    token: String,
}

impl SectionFrame {
    fn new(job: &Job) -> Result<Option<Self>> {
        // Keep the OS-native command path for non-UTF8 or unusually long paths.
        let Some(root) = job.scratch.path().to_str() else {
            return Ok(None);
        };
        let Some(args) = job
            .args
            .iter()
            .map(|a| a.to_str())
            .collect::<Option<Vec<_>>>()
        else {
            return Ok(None);
        };
        let token = Uuid::new_v4().simple().to_string();
        let mut request = serde_json::to_vec(&(&token, root, args))?;
        request.push(b'\n');
        Ok((request.len() <= 65536).then_some(Self { request, token }))
    }
}

struct IdleSection {
    worker: SectionProcess,
    expiry: tokio::task::AbortHandle,
}

impl IdleSection {
    fn park(worker: SectionProcess, slot: &Arc<Mutex<Option<Self>>>) -> Self {
        // Only the current idle interval can evict a worker. A timer never
        // owns the pool and cannot keep a child alive across API shutdown.
        let slot = Arc::downgrade(slot);
        let timer = tokio::spawn(async move {
            tokio::time::sleep(SECTION_IDLE).await;
            if let Some(slot) = slot.upgrade()
                && let Ok(mut idle) = slot.try_lock()
                && idle
                    .as_ref()
                    .is_some_and(|i| i.expiry.id() == tokio::task::id())
            {
                idle.take();
            }
        });
        Self {
            worker,
            expiry: timer.abort_handle(),
        }
    }
}

// Keep an explicit wait owner even during runtime shutdown. Tokio's
// kill_on_drop alone may leave an unreaped child when the API exits.
struct SectionChild(Option<std::process::Child>);

impl SectionChild {
    fn process(&mut self) -> &mut std::process::Child {
        self.0.as_mut().expect("child is owned until drop")
    }
}

impl Drop for SectionChild {
    fn drop(&mut self) {
        if let Some(mut child) = self.0.take() {
            let _ = child.kill();
            if let Ok(runtime) = tokio::runtime::Handle::try_current() {
                runtime.spawn_blocking(move || child.wait());
            } else {
                let _ = child.wait();
            }
        }
    }
}

struct SectionProcess {
    child: SectionChild,
    stdin: ChildStdin,
    stdout: ChildStdout,
    completed: usize,
}

impl SectionProcess {
    fn acquire(idle: Option<IdleSection>, python: &Path) -> Result<Self> {
        if let Some(IdleSection { mut worker, expiry }) = idle {
            expiry.abort();
            if worker.child.process().try_wait()?.is_none() {
                return Ok(worker);
            }
        }
        let process = std::process::Command::new(python)
            .args(["-E", "-s", "-B", "-m", "cad_samples.review.section_worker"])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .map_err(launch_error)?;
        let mut child = SectionChild(Some(process));
        let process = child.process();
        let stdin = ChildStdin::from_std(process.stdin.take().expect("piped stdin"))?;
        let stdout = ChildStdout::from_std(process.stdout.take().expect("piped stdout"))?;
        Ok(Self {
            child,
            stdin,
            stdout,
            completed: 0,
        })
    }

    async fn exchange(&mut self, frame: SectionFrame) -> std::io::Result<()> {
        let mut ack = [0; 32];
        self.stdin.write_all(&frame.request).await?;
        self.stdout.read_exact(&mut ack).await?;
        if ack != frame.token.as_bytes() {
            return Err(std::io::ErrorKind::InvalidData.into());
        }
        Ok(())
    }
}
