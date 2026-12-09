use marker_m1::{agent_supervisor::AgentSupervisor, api, slicing::Slicer, store::Store};
use std::{net::SocketAddr, path::PathBuf, sync::Arc, time::Duration};
use tokio::{process::Command, time::timeout};

#[path = "api/workbench_web.rs"]
mod workbench_web;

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
    let mut bambu_studio = None;
    let mut bambu_profiles = None;
    let mut docker_socket = PathBuf::from("/var/run/docker.sock");
    let mut scripted_replay = false;
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--data-dir" => root = args.next().ok_or("Missing --data-dir value")?.into(),
            "--bind" => bind = args.next().ok_or("Missing --bind value")?.parse()?,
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
            "--scripted-replay" => scripted_replay = true,
            "--docker-socket" => {
                docker_socket = args.next().ok_or("Missing --docker-socket value")?.into()
            }
            "--bambu-studio" => {
                bambu_studio = Some(args.next().ok_or("Missing --bambu-studio value")?.into());
            }
            "--bambu-profiles" => {
                bambu_profiles = Some(args.next().ok_or("Missing --bambu-profiles value")?.into());
            }
            "--help" | "-h" => {
                println!(
                    "marker-api [--data-dir DIR] [--bind 127.0.0.1:3000] [--web-dir DIST] [--cad-python PYTHON] [--agent-image IMAGE] [--scripted-replay [--source-agent-image IMAGE]] [--docker-socket PATH] [--bambu-studio PATH --bambu-profiles DIR]\nLocal, trusted-client API. Managed Agents require a prebuilt image and rootless Docker."
                );
                return Ok(());
            }
            _ => return Err(format!("Unknown argument: {arg}").into()),
        }
    }
    if source_agent_image.is_some() && !scripted_replay {
        return Err("--source-agent-image requires --scripted-replay".into());
    }
    if scripted_replay
        && (!bind.ip().is_loopback() || agent_image.is_none() || cad_python.is_none())
    {
        return Err(
            "Scripted replay requires a loopback listener, managed Agent image and CAD Python"
                .into(),
        );
    }
    let listener = tokio::net::TcpListener::bind(bind)
        .await
        .map_err(|error| format!("Cannot listen on {bind}: {error}"))?;
    if let Some(directory) = &web_dir {
        workbench_web::check_build(directory)?;
        let python = cad_python
            .as_ref()
            .ok_or("Production workbench requires --cad-python")?;
        if agent_image.is_none() {
            return Err("Production workbench requires --agent-image".into());
        }
        let (Some(studio), Some(profiles)) = (&bambu_studio, &bambu_profiles) else {
            return Err("Production workbench requires --bambu-studio and --bambu-profiles".into());
        };
        let studio: &PathBuf = studio;
        let profiles: &PathBuf = profiles;
        let mut cad = Command::new(python);
        cad.args([
            "-E",
            "-s",
            "-B",
            "-c",
            "import cadquery; import cad_samples.review.__main__",
        ]);
        startup_check("CAD Python", cad).await?;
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
    let store = Arc::new(
        Store::open(root.clone())
            .map_err(|e| format!("Data directory {}: {}", root.display(), e.message))?,
    );
    let slicer = match (bambu_studio, bambu_profiles) {
        (Some(studio), Some(profiles)) => Some(Arc::new(
            Slicer::open(&store, studio, profiles).map_err(|e| e.message)?,
        )),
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
                source_agent_image,
            )
            .await
            .map_err(|error| error.message)?,
        ),
        None => None,
    };
    let data_dir = root.canonicalize()?;
    let api = api::router_with_services(store, cad_python, supervisor.clone(), slicer);
    let app = match web_dir {
        Some(directory) => workbench_web::mount(api, directory, &data_dir)?,
        None => api,
    };
    println!("LISTENING http://{}", listener.local_addr()?);
    let served = axum::serve(listener, app)
        .with_graceful_shutdown(async {
            let mut terminate =
                tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
                    .expect("install SIGTERM handler");
            tokio::select! {
                _ = terminate.recv() => {},
                _ = tokio::signal::ctrl_c() => {},
            }
        })
        .await;
    if let Some(supervisor) = supervisor {
        supervisor.stop().await;
    }
    served?;
    Ok(())
}
