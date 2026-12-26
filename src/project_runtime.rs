//! The API binds attempts to projects before any isolation backend is called.
use crate::store::{Result, Store};
use futures_util::future::BoxFuture;
use std::{path::PathBuf, sync::Arc};
use tokio::net::UnixStream;

mod docker;

#[derive(Clone)]
pub(crate) struct ProjectRuntime(Arc<dyn ProjectIsolation>);

#[derive(Clone)]
pub(crate) struct Scope {
    isolation: Arc<dyn ProjectIsolation>,
    binding: Binding,
}

#[derive(Clone)]
struct Binding {
    project: String,
    attempt: String,
}

#[derive(Clone, Copy)]
pub(crate) enum Operation {
    Plan,
    Stage,
    Query,
    Build,
}

/// A connected stream carries only the operation payload. Cleanup acknowledgments
/// are separate barriers and cannot be requested as data streams.
trait ProjectIsolation: Send + Sync {
    fn reachable(&self) -> BoxFuture<'_, Option<bool>>;
    fn reset(&self) -> BoxFuture<'_, Result<()>>;
    fn connect(&self, binding: &Binding, op: Operation) -> BoxFuture<'_, Result<UnixStream>>;
    fn settle(&self, binding: &Binding) -> BoxFuture<'_, Result<()>>;
}

impl ProjectRuntime {
    pub(crate) async fn open(path: PathBuf) -> Result<Self> {
        let runtime = Self(Arc::new(docker::DockerBroker(path)));
        // An exclusive API process lock must already be held. Old tasks are
        // never adopted or replayed, even after a lost provider response.
        runtime.0.reset().await?;
        Ok(runtime)
    }

    pub(crate) async fn manager_reachable(&self) -> Option<bool> {
        self.0.reachable().await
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
            isolation: self.0.clone(),
            binding: Binding {
                project,
                attempt: aid.to_owned(),
            },
        })
    }
}

impl Scope {
    pub(crate) async fn connect(&self, operation: Operation) -> Result<UnixStream> {
        self.isolation.connect(&self.binding, operation).await
    }

    pub(crate) async fn settle(&self) -> Result<()> {
        self.isolation.settle(&self.binding).await
    }
}
