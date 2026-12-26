//! Two frozen public inputs, then one user-initiated build through the ordinary composer.
use marker_m1::source_project::ProjectGoal;
use serde_json::json;
use std::process::{Command, Stdio};

#[test]
#[ignore = "requires web/dist, Chromium, Playwright and the project's CAD Python"]
fn edit_a_selected_historical_washer() {
    let recipes = [8.8, 10.2].map(|bore| {
        let goal = json!({
            "command": "create_cad_source_project", "side_mm": 40,
            "hole_diameter_mm": bore, "thickness_mm": 4,
        });
        ProjectGoal::read(&goal.to_string()).unwrap().files()
    });
    let mut child = Command::new("python3")
        .args([
            "-B",
            "tests/worker_washer_chat.py",
            env!("CARGO_BIN_EXE_marker-api"),
        ])
        .env_remove("OPENAI_API_KEY")
        .env_remove("MARKER_PROVIDER_ACCESS_FILE")
        .env_remove("MARKER_SLICE_SCRATCH")
        .env("OPENBLAS_NUM_THREADS", "1")
        .env("OMP_NUM_THREADS", "1")
        .stdin(Stdio::piped())
        .spawn()
        .unwrap();
    serde_json::to_writer(child.stdin.take().unwrap(), &recipes).unwrap();
    assert!(child.wait().unwrap().success());
}
