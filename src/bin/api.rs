use marker_m1::{api, store::Store};
use std::{net::SocketAddr, path::PathBuf, sync::Arc};

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut root = PathBuf::from("data");
    let mut bind: SocketAddr = "127.0.0.1:3000".parse()?;
    let mut cad_python = None;
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--data-dir" => root = args.next().ok_or("Missing --data-dir value")?.into(),
            "--bind" => bind = args.next().ok_or("Missing --bind value")?.parse()?,
            "--cad-python" => {
                cad_python = Some(args.next().ok_or("Missing --cad-python value")?.into())
            }
            "--help" | "-h" => {
                println!(
                    "marker-api [--data-dir DIR] [--bind 127.0.0.1:3000] [--cad-python PYTHON]\nLocal, trusted-client M1 contract API. Run from the repository root to enable CAD queries."
                );
                return Ok(());
            }
            _ => return Err(format!("Unknown argument: {arg}").into()),
        }
    }
    let store = Store::open(root).map_err(|e| e.message)?;
    let listener = tokio::net::TcpListener::bind(bind).await?;
    println!("LISTENING http://{}", listener.local_addr()?);
    axum::serve(listener, api::router_with_cad(Arc::new(store), cad_python)).await?;
    Ok(())
}
