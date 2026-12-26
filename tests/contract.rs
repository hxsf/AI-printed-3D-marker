//! Exercise the public HTTP/CLI entry points rather than the storage implementation.
#[test]
fn responses_transport_contract() {
    let result = std::process::Command::new("python3")
        .arg("-I")
        .arg(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/tests/provider_responses.py"
        ))
        .status()
        .expect("Responses transport checks require Python 3 (standard library only)");
    assert!(result.success(), "Responses transport contract failed");
}

#[test]
fn http_contract_with_separate_processes() {
    let bin = std::path::Path::new(env!("CARGO_BIN_EXE_marker-api"));
    // Both binaries must be built by Cargo, even though Python orchestrates them.
    assert!(std::path::Path::new(env!("CARGO_BIN_EXE_fake-agent")).is_file());
    let result = std::process::Command::new("python3")
        .arg(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/tests/http_contract.py"
        ))
        .arg("--bin-dir")
        .arg(bin.parent().unwrap())
        .status()
        .expect("HTTP integration checks require Python 3 (standard library only)");
    assert!(result.success(), "HTTP contract acceptance failed");
}

#[test]
fn legacy_sqlite_migration_through_http() {
    let bin = std::path::Path::new(env!("CARGO_BIN_EXE_marker-api"));
    let result = std::process::Command::new("python3")
        .arg(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/tests/migration_contract.py"
        ))
        .arg("--bin-dir")
        .arg(bin.parent().unwrap())
        .status()
        .expect("Migration check requires Python 3 (standard library only)");
    assert!(
        result.success(),
        "Legacy SQLite migration acceptance failed"
    );
}

#[test]
fn project_sessions_through_http() {
    let bin = std::path::Path::new(env!("CARGO_BIN_EXE_marker-api"));
    let result = std::process::Command::new("python3")
        .arg(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/tests/project_sessions_http.py"
        ))
        .arg("--bin-dir")
        .arg(bin.parent().unwrap())
        .status()
        .expect("Project checks require Python 3 (standard library only)");
    assert!(result.success(), "Project sessions acceptance failed");
}
