//! Local proof on a disposable, offline store only. The only file input is stdin.
//! Run with tests/step_origin_http.py. This is not a second application server.
use marker_m1::{snapshot::StagedStep, store::Store};
use std::{io::Read, path::Path, process::Stdio, time::Duration};
use tokio::{io::AsyncWriteExt, process::Command, time::timeout};
use uuid::Uuid;

#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<(), String> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let [project, submission] = args.as_slice() else {
        return Err("Expected project and submission UUIDs".into());
    };
    if args.iter().any(|s| Uuid::parse_str(s).is_err())
        || !Path::new(".step-origin-test").is_file()
        || !Path::new("state.sqlite3").is_file()
    {
        return Err("Run only inside the disposable proof directory".into());
    }
    let mut staged = Vec::new();
    std::io::stdin()
        .take(StagedStep::MAX_BYTES as u64 + 1)
        .read_to_end(&mut staged)
        .map_err(|e| e.to_string())?;
    let origin = StagedStep::public_sample(&staged).map_err(|e| e.message)?;
    let scratch = tempfile::tempdir().map_err(|e| e.to_string())?;
    let mut worker = Command::new("python3")
        .args([
            "-I",
            "-B",
            concat!(env!("CARGO_MANIFEST_DIR"), "/examples/step_origin.py"),
        ])
        .current_dir(scratch.path())
        .env_clear()
        .env("PATH", std::env::var_os("PATH").ok_or("Missing PATH")?)
        .env("HOME", scratch.path())
        .env("TMPDIR", scratch.path())
        .env("OPENBLAS_NUM_THREADS", "1")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .kill_on_drop(true)
        .spawn()
        .map_err(|e| e.to_string())?;
    let output = timeout(Duration::from_secs(30), async {
        worker.stdin.take().unwrap().write_all(&staged).await?;
        worker.wait_with_output().await
    })
    .await
    .map_err(|_| "STEP conversion deadline")?
    .map_err(|e| e.to_string())?;
    if !output.status.success() || output.stdout.len() > 12 * 1024 * 1024 {
        return Err("STEP conversion failed".into());
    }
    let input = serde_json::from_slice(&output.stdout).map_err(|e| e.to_string())?;
    let store = Store::open(".".into()).map_err(|e| e.code)?;
    let result = store
        .import_step_session(project, submission, "STEP 只读评审", origin, input)
        .map_err(|e| e.code)?;
    println!("{result}");
    Ok(())
}
