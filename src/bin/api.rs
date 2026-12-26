use marker_m1::{
    agent_supervisor::{AgentSupervisor, SourceAgentOptions},
    api,
    slicing::Slicer,
    store::Store,
};
use std::{
    net::SocketAddr, os::unix::fs::PermissionsExt, path::PathBuf, sync::Arc, time::Duration,
};
use tokio::{process::Command, time::timeout};

#[path = "api/workbench_web.rs"]
mod workbench_web;

fn check_review_only_options(
    enabled: bool,
    has_web: bool,
    has_cad_python: bool,
    incompatible: &[(&str, bool)],
) -> Result<(), String> {
    if !enabled {
        return Ok(());
    }
    if let Some((option, _)) = incompatible.iter().find(|(_, supplied)| *supplied) {
        return Err(format!("--review-only cannot be combined with {option}"));
    }
    if !has_web {
        return Err("--review-only requires --web-dir".into());
    }
    if !has_cad_python {
        return Err("--review-only requires --cad-python".into());
    }
    Ok(())
}

fn local_trial_binding(single_worker: bool, bind: SocketAddr) -> bool {
    single_worker && bind.ip() == std::net::Ipv4Addr::LOCALHOST
}

fn check_single_worker_options(
    enabled: bool,
    has_web: bool,
    has_cad_python: bool,
    incompatible: &[(&str, bool)],
) -> Result<(), String> {
    if !enabled {
        return Ok(());
    }
    if let Some((option, _)) = incompatible.iter().find(|(_, supplied)| *supplied) {
        return Err(format!("--single-worker cannot be combined with {option}"));
    }
    if !has_web || !has_cad_python {
        return Err("--single-worker requires --web-dir and --cad-python".into());
    }
    Ok(())
}

async fn startup_check(
    label: &str,
    mut command: Command,
) -> Result<(), Box<dyn std::error::Error>> {
    let output = timeout(Duration::from_secs(30), command.kill_on_drop(true).output())
        .await
        .map_err(|_| format!("{label} startup check timed out"))?
        .map_err(|error| format!("{label} startup check could not execute: {error}"))?;
    if !output.status.success() {
        return Err(format!(
            "{label} startup check failed: {}",
            String::from_utf8_lossy(&output.stderr).trim()
        )
        .into());
    }
    let description = String::from_utf8_lossy(&output.stdout);
    if !description.trim().is_empty() {
        eprintln!("{label}: {}", description.trim());
    }
    Ok(())
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut root = PathBuf::from("data");
    let mut bind: SocketAddr = "127.0.0.1:3000".parse()?;
    let mut web_dir = None;
    let mut cad_python = None;
    let mut agent_image = None;
    let mut source_agent_image = None;
    let mut initial_project_decision = None;
    let mut bambu_studio = None;
    let mut bambu_profiles = None;
    let mut docker_socket = PathBuf::from("/var/run/docker.sock");
    let mut docker_socket_supplied = false;
    let mut scripted_replay = false;
    let mut review_only = false;
    let mut single_worker = false;
    let mut worker_initial_decision: Option<PathBuf> = None;
    let mut feedback_limit = None;
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--data-dir" => root = args.next().ok_or("Missing --data-dir value")?.into(),
            "--bind" => bind = args.next().ok_or("Missing --bind value")?.parse()?,
            "--feedback-storage-bytes" => {
                let value: u64 = args
                    .next()
                    .ok_or("Missing --feedback-storage-bytes value")?
                    .parse()?;
                if value == 0 || value > i64::MAX as u64 {
                    return Err(
                        "--feedback-storage-bytes must be a positive signed-64-bit byte limit"
                            .into(),
                    );
                }
                feedback_limit = Some(value);
            }
            "--web-dir" => {
                web_dir = Some(PathBuf::from(args.next().ok_or("Missing --web-dir value")?))
            }
            "--cad-python" => {
                cad_python = Some(args.next().ok_or("Missing --cad-python value")?.into())
            }
            "--agent-image" => {
                agent_image = Some(args.next().ok_or("Missing --agent-image value")?)
            }
            "--source-agent-image" => {
                source_agent_image = Some(args.next().ok_or("Missing --source-agent-image value")?)
            }
            "--initial-project-decision" => {
                initial_project_decision = Some(PathBuf::from(
                    args.next()
                        .ok_or("Missing --initial-project-decision executable")?,
                ));
            }
            "--scripted-replay" => scripted_replay = true,
            "--review-only" => review_only = true,
            "--single-worker" => single_worker = true,
            "--worker-initial-project-decision" => {
                worker_initial_decision = Some(PathBuf::from(
                    args.next()
                        .ok_or("--worker-initial-project-decision requires an executable")?,
                ))
            }
            "--docker-socket" => {
                docker_socket = args.next().ok_or("Missing --docker-socket value")?.into();
                docker_socket_supplied = true;
            }
            "--bambu-studio" => {
                bambu_studio = Some(args.next().ok_or("Missing --bambu-studio value")?.into());
            }
            "--bambu-profiles" => {
                bambu_profiles = Some(args.next().ok_or("Missing --bambu-profiles value")?.into());
            }
            "--help" | "-h" => {
                println!(
                    "marker-api [--data-dir DIR] [--bind 127.0.0.1:3000] [--feedback-storage-bytes BYTES] [--web-dir DIST] [--cad-python PYTHON] [--review-only | --single-worker] [--agent-image IMAGE] [--source-agent-image IMAGE] [--scripted-replay [--initial-project-decision EXEC]] [--docker-socket PATH] [--bambu-studio PATH --bambu-profiles DIR]\nLocal, trusted-client API. Managed Agents require a prebuilt image and rootless Docker. Feedback budget defaults to 64 MiB for a new store; omission preserves the stored limit.\n--review-only requires --web-dir and --cad-python for production Web and real CAD queries; no modeling or slicing. Agent, replay, decision, Docker socket and Bambu options are prohibited. --single-worker requires production Web and CAD queries, and queues fixed-template edits, bounded read-only STEP origins and optionally a frozen initial washer (--worker-initial-project-decision EXEC) for a separate trusted Worker. It excludes review-only, managed Docker, replay, and managed decision. Optional slicing requires both Bambu options. No automatic worker takeover. Container listeners may bind 0.0.0.0; publish the host port on loopback only."
                );
                return Ok(());
            }
            _ => return Err(format!("Unknown argument: {arg}").into()),
        }
    }
    check_review_only_options(
        review_only,
        web_dir.is_some(),
        cad_python.is_some(),
        &[
            ("--agent-image", agent_image.is_some()),
            ("--source-agent-image", source_agent_image.is_some()),
            ("--scripted-replay", scripted_replay),
            (
                "--initial-project-decision",
                initial_project_decision.is_some(),
            ),
            ("--docker-socket", docker_socket_supplied),
            ("--bambu-studio", bambu_studio.is_some()),
            ("--bambu-profiles", bambu_profiles.is_some()),
        ],
    )?;
    check_single_worker_options(
        single_worker,
        web_dir.is_some(),
        cad_python.is_some(),
        &[
            ("--review-only", review_only),
            ("--agent-image", agent_image.is_some()),
            ("--source-agent-image", source_agent_image.is_some()),
            ("--scripted-replay", scripted_replay),
            (
                "--initial-project-decision",
                initial_project_decision.is_some(),
            ),
            ("--docker-socket", docker_socket_supplied),
        ],
    )?;
    let worker_initial_decision = if let Some(path) = worker_initial_decision {
        if !single_worker {
            return Err("--worker-initial-project-decision requires --single-worker".into());
        }
        let path = path
            .canonicalize()
            .map_err(|_| "Worker initial decision executable is unavailable")?;
        let metadata = path.metadata()?;
        if !metadata.is_file()
            || metadata.permissions().mode() & 0o111 == 0
            || path.to_str().is_none()
        {
            return Err("Worker initial decision must be an executable UTF-8 file path".into());
        }
        Some(path)
    } else {
        None
    };
    let initial_project_decision = if let Some(path) = initial_project_decision {
        if !scripted_replay {
            return Err("--initial-project-decision requires --scripted-replay".into());
        }
        let path = path.canonicalize().map_err(|error| {
            format!(
                "Initial project decision executable {}: {error}",
                path.display()
            )
        })?;
        let metadata = path.metadata().map_err(|error| {
            format!(
                "Initial project decision executable {}: {error}",
                path.display()
            )
        })?;
        if !metadata.is_file()
            || metadata.permissions().mode() & 0o111 == 0
            || path.to_str().is_none_or(|path| path.contains(','))
        {
            return Err("Initial project decision must be an executable file with a UTF-8 path without commas".into());
        }
        Some(path)
    } else {
        None
    };
    if scripted_replay
        && (!bind.ip().is_loopback() || agent_image.is_none() || cad_python.is_none())
    {
        return Err(
            "Scripted replay requires a loopback listener, managed Agent image and CAD Python"
                .into(),
        );
    }
    // A missing project must not expose dedicated model settings on a LAN
    // listener, or route the request to the worker's initial-model executable.
    if api::selected_provider_requested()
        && (!cfg!(feature = "pcb-inspect")
            || !local_trial_binding(single_worker, bind)
            || worker_initial_decision.is_some())
    {
        return Err("Selected model settings require pcb-inspect and a private --single-worker on 127.0.0.1 without an initial decision executable".into());
    }
    #[cfg(feature = "pcb-inspect")]
    if std::env::var_os("MARKER_PCB_TRIAL_PROJECT_ID").is_some()
        && !local_trial_binding(single_worker, bind)
    {
        return Err("Local PCB trials require --single-worker on 127.0.0.1".into());
    }
    let managed_source = agent_image.is_some()
        && !scripted_replay
        && std::env::var_os("MARKER_PROVIDER_ACCESS_FILE").is_some();
    if source_agent_image.is_some() && !scripted_replay && !managed_source {
        return Err(
            "--source-agent-image requires managed source access or --scripted-replay".into(),
        );
    }
    if managed_source && !bind.ip().is_loopback() {
        return Err("Managed source model access requires a loopback listener".into());
    }
    let listener = tokio::net::TcpListener::bind(bind)
        .await
        .map_err(|error| format!("Cannot listen on {bind}: {error}"))?;
    if let Some(directory) = &web_dir {
        workbench_web::check_build(directory)?;
        let python = cad_python
            .as_ref()
            .ok_or("Production workbench requires --cad-python")?;
        let bambu_configuration = if review_only
            || ((single_worker || managed_source)
                && bambu_studio.is_none()
                && bambu_profiles.is_none())
        {
            None
        } else {
            if !single_worker && agent_image.is_none() {
                return Err("Production workbench requires --agent-image".into());
            }
            let (Some(studio), Some(profiles)) = (&bambu_studio, &bambu_profiles) else {
                return Err(
                    "Production workbench requires --bambu-studio and --bambu-profiles".into(),
                );
            };
            Some((studio, profiles))
        };
        let mut cad = Command::new(python);
        cad.args([
            "-E",
            "-s",
            "-B",
            "-c",
            "import cadquery; import cad_samples.review.__main__",
        ]);
        startup_check("CAD Python", cad).await?;
        if let Some((studio, profiles)) = bambu_configuration {
            let studio: &PathBuf = studio;
            let profiles: &PathBuf = profiles;
            let mut bambu = Command::new("python3");
            bambu
                .args([
                    "-I",
                    "-c",
                    include_str!("../../slicer/bambu_job.py"),
                    "--check",
                ])
                .arg(studio.canonicalize().map_err(|error| {
                    format!("Bambu Studio executable {}: {error}", studio.display())
                })?)
                .arg(profiles.canonicalize().map_err(|error| {
                    format!("Bambu Studio profiles {}: {error}", profiles.display())
                })?);
            startup_check("Bambu Studio", bambu).await?;
        }
    }
    let store = Arc::new(
        Store::open_with_feedback_budget(root.clone(), feedback_limit)
            .map_err(|e| format!("Data directory {}: {}", root.display(), e.message))?,
    );
    // Hold the local owner lock through shutdown. A second server must not
    // mistake an in-flight provider request for an interrupted one.
    let _worker_owner = single_worker
        .then(|| store.start_single_worker())
        .transpose()
        .map_err(|e| e.message)?;
    let scratch = std::env::var_os("MARKER_SLICE_SCRATCH").filter(|_| single_worker);
    if scratch.is_some() && (bambu_studio.is_some() || bambu_profiles.is_some()) {
        return Err("Choose either Worker or local Bambu slicing".into());
    }
    let slicer = match (bambu_studio, bambu_profiles) {
        (Some(studio), Some(profiles)) => Some(Arc::new(
            Slicer::open(&store, studio, profiles).map_err(|e| e.message)?,
        )),
        (None, None) if scratch.is_some() => {
            let root = scratch.unwrap();
            if root.is_empty() {
                return Err("Empty MARKER_SLICE_SCRATCH".into());
            }
            Some(Arc::new(
                Slicer::worker(&store, root.into()).map_err(|e| e.message)?,
            ))
        }
        (None, None) => None,
        _ => return Err("Pass both --bambu-studio and --bambu-profiles to enable slicing".into()),
    };
    let supervisor = match agent_image {
        Some(image) => Some(
            AgentSupervisor::open(
                store.clone(),
                docker_socket,
                image,
                web_dir.is_some(),
                cad_python.clone(),
                scripted_replay,
                SourceAgentOptions {
                    image: source_agent_image,
                    initial_project_decision,
                },
            )
            .await
            .map_err(|error| error.message)?,
        ),
        None => None,
    };
    let data_dir = root.canonicalize()?;
    let stream_shutdown = store.clone();
    let api = if single_worker {
        api::router_with_remote_initial(store, cad_python, worker_initial_decision, slicer)
    } else {
        api::router_with_services(store, cad_python, supervisor.clone(), slicer)
    };
    let app = match web_dir {
        Some(directory) => workbench_web::mount(api, directory, &data_dir)?,
        None => api,
    };
    println!("LISTENING http://{}", listener.local_addr()?);
    let served = axum::serve(listener, app)
        .with_graceful_shutdown(async move {
            let mut terminate =
                tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
                    .expect("install SIGTERM handler");
            tokio::select! {
                _ = terminate.recv() => {},
                _ = tokio::signal::ctrl_c() => {},
            }
            stream_shutdown.close_event_streams();
        })
        .await;
    if let Some(supervisor) = supervisor {
        supervisor.stop().await;
    }
    served?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::{check_review_only_options, check_single_worker_options};

    #[cfg(feature = "pcb-inspect")]
    #[test]
    fn pcb_trials_are_only_available_on_the_private_ipv4_worker() {
        use super::local_trial_binding;
        let local = "127.0.0.1:0".parse().unwrap();
        assert!(local_trial_binding(true, local));
        assert!(!local_trial_binding(false, local));
        for address in ["0.0.0.0:8080", "192.0.2.1:8080", "[::]:8080", "[::1]:8080"] {
            assert!(!local_trial_binding(true, address.parse().unwrap()));
        }
    }

    #[test]
    fn single_worker_is_explicit_and_excludes_other_execution_modes() {
        assert!(check_single_worker_options(false, false, false, &[]).is_ok());
        assert!(check_single_worker_options(true, true, true, &[]).is_ok());
        assert!(check_single_worker_options(true, false, true, &[]).is_err());
        assert!(check_single_worker_options(true, true, false, &[]).is_err());
        for option in [
            "--review-only",
            "--agent-image",
            "--source-agent-image",
            "--scripted-replay",
            "--initial-project-decision",
            "--docker-socket",
        ] {
            assert_eq!(
                check_single_worker_options(true, true, true, &[(option, true)]).unwrap_err(),
                format!("--single-worker cannot be combined with {option}")
            );
        }
    }

    #[test]
    fn review_only_requires_web_and_real_query_configuration() {
        assert_eq!(
            check_review_only_options(true, false, true, &[]).unwrap_err(),
            "--review-only requires --web-dir"
        );
        assert_eq!(
            check_review_only_options(true, true, false, &[]).unwrap_err(),
            "--review-only requires --cad-python"
        );
        assert!(check_review_only_options(true, true, true, &[]).is_ok());
    }

    #[test]
    fn review_only_rejects_modeling_slicing_and_docker_options() {
        for option in [
            "--agent-image",
            "--source-agent-image",
            "--scripted-replay",
            "--initial-project-decision",
            "--docker-socket",
            "--bambu-studio",
            "--bambu-profiles",
        ] {
            assert_eq!(
                check_review_only_options(true, true, true, &[(option, true)]).unwrap_err(),
                format!("--review-only cannot be combined with {option}")
            );
        }
    }

    #[test]
    fn review_only_does_not_change_default_mode_validation() {
        assert!(check_review_only_options(false, false, false, &[]).is_ok());
        assert!(check_review_only_options(false, true, true, &[("--agent-image", true)]).is_ok());
    }
}
