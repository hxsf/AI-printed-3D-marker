use axum::{
    Json, Router,
    http::{StatusCode, header},
    response::{IntoResponse, Response},
    routing::get,
};
use serde::{Deserialize, Serialize};
use std::{
    error::Error,
    fs,
    io::ErrorKind,
    path::{Path, PathBuf},
};
use tower_http::services::{ServeDir, ServeFile};

const CATALOG: &str = "workbench-sessions.json";

#[derive(Deserialize, Serialize)]
struct Catalog {
    project: String,
    sessions: Vec<CatalogSession>,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
struct CatalogSession {
    id: String,
    name: String,
    #[serde(default)]
    fixture_replay: bool,
}

fn read_catalog(path: &Path) -> Result<Catalog, Box<dyn Error>> {
    match fs::read(path) {
        Ok(bytes) => Ok(serde_json::from_slice(&bytes)?),
        Err(error) if error.kind() == ErrorKind::NotFound => Ok(Catalog {
            project: "AI-printed-3D-marker".into(),
            sessions: Vec::new(),
        }),
        Err(error) => Err(error.into()),
    }
}

pub fn check_build(directory: &Path) -> Result<(), Box<dyn Error>> {
    let index = directory.join("index.html");
    if !index.is_file() || !directory.join("assets").is_dir() {
        return Err(format!(
            "Production Web build missing in {}. Run deploy/workbench build.",
            directory.display()
        )
        .into());
    }
    fs::File::open(index)?;
    Ok(())
}

pub fn mount(api: Router, directory: PathBuf, data: &Path) -> Result<Router, Box<dyn Error>> {
    let catalog = data.join(CATALOG);
    read_catalog(&catalog)
        .map_err(|error| format!("Invalid workbench catalog {}: {error}", catalog.display()))?;
    Ok(api
        .route_service("/", ServeFile::new(directory.join("index.html")))
        .nest_service("/assets", ServeDir::new(directory.join("assets")))
        .route(
            "/workbench-sessions.json",
            get(move || async move {
                let read_path = catalog.clone();
                let result = tokio::task::spawn_blocking(move || {
                    read_catalog(&read_path)
                        .map_err(|error| format!("{}: {error}", read_path.display()))
                })
                .await;
                let response: Response = match result {
                    Ok(Ok(catalog)) => Json(catalog).into_response(),
                    error => {
                        match error {
                            Ok(Err(error)) => eprintln!("Workbench catalog: {error}"),
                            Err(error) => eprintln!("Workbench catalog worker: {error}"),
                            _ => unreachable!(),
                        }
                        (
                            StatusCode::INTERNAL_SERVER_ERROR,
                            Json(serde_json::json!({"error": {"code": "catalog_unavailable",
                                "message": "无法读取本机工作台会话配置"}})),
                        )
                            .into_response()
                    }
                };
                ([(header::CACHE_CONTROL, "no-store")], response)
            }),
        ))
}
