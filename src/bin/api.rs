use marker_m1::{agent_supervisor::AgentSupervisor, api, slicing::Slicer, store::Store};
use std::{net::SocketAddr, path::PathBuf, sync::Arc};

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut root = PathBuf::from("data");
    let mut bind: SocketAddr = "127.0.0.1:3000".parse()?;
    let mut cad_python = None;
    let mut agent_image = None;
    let mut bambu_studio = None;
    let mut bambu_profiles = None;
    let mut docker_socket = PathBuf::from("/var/run/docker.sock");
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--data-dir" => root = args.next().ok_or("Missing --data-dir value")?.into(),
            "--bind" => bind = args.next().ok_or("Missing --bind value")?.parse()?,
            "--cad-python" => {
                cad_python = Some(args.next().ok_or("Missing --cad-python value")?.into())
            }
            "--agent-image" => {
                agent_image = Some(args.next().ok_or("Missing --agent-image value")?)
            }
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
                    "marker-api [--data-dir DIR] [--bind 127.0.0.1:3000] [--cad-python PYTHON] [--agent-image IMAGE] [--docker-socket PATH] [--bambu-studio PATH --bambu-profiles DIR]\nLocal, trusted-client API. Managed Agents require a prebuilt image and rootless Docker."
                );
                return Ok(());
            }
            _ => return Err(format!("Unknown argument: {arg}").into()),
        }
    }
    let listener = tokio::net::TcpListener::bind(bind).await?;
    let store = Arc::new(Store::open(root).map_err(|e| e.message)?);
    let slicer = match (bambu_studio, bambu_profiles) {
        (Some(studio), Some(profiles)) => Some(Arc::new(
            Slicer::open(&store, studio, profiles).map_err(|e| e.message)?,
        )),
        (None, None) => None,
        _ => return Err("Pass both --bambu-studio and --bambu-profiles to enable slicing".into()),
    };
    let supervisor = match agent_image {
        Some(image) => Some(
            AgentSupervisor::open(store.clone(), docker_socket, image, cad_python.clone())
                .await
                .map_err(|error| error.message)?,
        ),
        None => None,
    };
    println!("LISTENING http://{}", listener.local_addr()?);
    axum::serve(
        listener,
        api::router_with_services(store, cad_python, supervisor.clone(), slicer),
    )
    .with_graceful_shutdown(async move {
        let mut terminate =
            tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
                .expect("install SIGTERM handler");
        tokio::select! {
            _ = terminate.recv() => {},
            _ = tokio::signal::ctrl_c() => {},
        }
        if let Some(supervisor) = supervisor {
            supervisor.stop().await;
        }
    })
    .await?;
    Ok(())
}
