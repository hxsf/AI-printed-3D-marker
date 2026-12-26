//! Private control plane. Only the broker owns a Docker endpoint. The API
//! derives the project from its own membership table, never the HTTP payload.
use crate::store::{Error, Result, Store};
use serde_json::json;
use std::{path::PathBuf, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::UnixStream,
    time::timeout,
};

#[derive(Clone)]
pub(crate) struct ProjectRuntime(PathBuf);

#[derive(Clone)]
pub(crate) struct Scope {
    runtime: ProjectRuntime,
    project: String,
    attempt: String,
}

#[derive(Clone, Copy)]
pub(crate) enum Operation {
    Plan,
    Stage,
    Query,
    Build,
    Settle,
}

fn unavailable() -> Error {
    Error::new(
        503,
        "project_worker_unavailable",
        "项目 Worker 不可用，请检查项目调度器和 Docker 环境。",
    )
}

impl ProjectRuntime {
    pub(crate) async fn open(path: PathBuf) -> Result<Self> {
        let runtime = Self(path);
        // An exclusive API process lock must already be held. Old tasks are
        // never adopted or replayed, even after a lost provider response.
        runtime.connect(json!({"op":"reset"})).await?;
        Ok(runtime)
    }

    async fn connect(&self, header: serde_json::Value) -> Result<UnixStream> {
        timeout(Duration::from_secs(120), async {
            let mut stream = UnixStream::connect(&self.0)
                .await
                .map_err(|_| unavailable())?;
            let mut line = serde_json::to_vec(&header)?;
            line.push(b'\n');
            stream.write_all(&line).await.map_err(|_| unavailable())?;
            let mut ack = [0u8; 3];
            stream
                .read_exact(&mut ack)
                .await
                .map_err(|_| unavailable())?;
            if &ack != b"OK\n" {
                return Err(unavailable());
            }
            Ok(stream)
        })
        .await
        .map_err(|_| unavailable())?
    }

    pub(crate) fn scope(&self, store: &Store, sid: &str, aid: &str) -> Result<Scope> {
        // Sessions created without a project via the standalone session API
        // get their own Worker. There is no global fallback project.
        let project = store.connection()?.query_row(
            "SELECT COALESCE(m.project_id, a.session_id) FROM attempts a
             LEFT JOIN project_sessions m ON m.session_id=a.session_id
             WHERE a.id=?1 AND a.session_id=?2",
            [aid, sid],
            |row| row.get(0),
        )?;
        Ok(Scope {
            runtime: self.clone(),
            project,
            attempt: aid.to_owned(),
        })
    }
}

impl Scope {
    pub(crate) async fn connect(&self, operation: Operation) -> Result<UnixStream> {
        let op = match operation {
            Operation::Plan => "plan",
            Operation::Stage => "stage",
            Operation::Query => "query",
            Operation::Build => "build",
            Operation::Settle => "settle",
        };
        self.runtime
            .connect(json!({"op":op, "project":self.project,"attempt":self.attempt}))
            .await
    }
    pub(crate) async fn settle(&self) -> Result<()> {
        self.connect(Operation::Settle).await.map(drop)
    }
}
