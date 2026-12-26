//! Only the broker owns a Docker endpoint. This client speaks its private UDS protocol.
use super::{Binding, Operation, ProjectIsolation};
use crate::store::{Error, Result};
use futures_util::future::BoxFuture;
use serde_json::{Value, json};
use std::{path::PathBuf, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::UnixStream,
    time::timeout,
};

pub(super) struct DockerBroker(pub(super) PathBuf);

fn unavailable() -> Error {
    Error::new(
        503,
        "project_worker_unavailable",
        "项目 Worker 不可用，请检查项目调度器和 Docker 环境。",
    )
}

impl DockerBroker {
    async fn handshake(&self, header: Value) -> Result<UnixStream> {
        // The manager can still be finishing a cancelled cold launch and
        // removal when it receives a barrier. Allow its cleanup deadline.
        let deadline = match header["op"].as_str() {
            Some("reset" | "settle") => 315,
            _ => 135,
        };
        timeout(Duration::from_secs(deadline), async {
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
}

impl ProjectIsolation for DockerBroker {
    // The broker closes an empty stream without invoking a command. No reset,
    // project allocation or Docker call. A timeout gives no definite answer.
    fn reachable(&self) -> BoxFuture<'_, Option<bool>> {
        Box::pin(async move {
            timeout(Duration::from_millis(400), UnixStream::connect(&self.0))
                .await
                .ok()
                .map(|stream| stream.is_ok())
        })
    }

    fn reset(&self) -> BoxFuture<'_, Result<()>> {
        Box::pin(async move { self.handshake(json!({"op":"reset"})).await.map(drop) })
    }

    fn connect(&self, binding: &Binding, op: Operation) -> BoxFuture<'_, Result<UnixStream>> {
        let op = match op {
            Operation::Plan => "plan",
            Operation::Stage => "stage",
            Operation::Query => "query",
            Operation::Build => "build",
        };
        let header = json!({"op":op, "project":binding.project, "attempt":binding.attempt});
        Box::pin(self.handshake(header))
    }

    fn settle(&self, binding: &Binding) -> BoxFuture<'_, Result<()>> {
        let header = json!({"op":"settle", "project":binding.project, "attempt":binding.attempt});
        Box::pin(async move { self.handshake(header).await.map(drop) })
    }
}
