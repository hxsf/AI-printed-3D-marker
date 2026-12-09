CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    model_uid TEXT NOT NULL UNIQUE,
    input_revision INTEGER NOT NULL DEFAULT 0 CHECK(input_revision >= 0),
    current_attempt_id TEXT REFERENCES attempts(id),
    current_preview_id TEXT REFERENCES previews(id),
    state TEXT NOT NULL DEFAULT 'idle' CHECK(state IN ('idle','running'))
);
CREATE TABLE IF NOT EXISTS attempts (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    input_revision INTEGER NOT NULL,
    base_preview_id TEXT REFERENCES previews(id),
    goal TEXT NOT NULL,
    workspace_path TEXT NOT NULL UNIQUE,
    checkpoint TEXT,
    state TEXT NOT NULL DEFAULT 'running' CHECK(state IN ('running','superseded','completed','failed')),
    UNIQUE(session_id,input_revision)
);
CREATE TABLE IF NOT EXISTS previews (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    attempt_id TEXT NOT NULL REFERENCES attempts(id),
    input_revision INTEGER NOT NULL,
    base_preview_id TEXT REFERENCES previews(id),
    source_python TEXT NOT NULL,
    parameters TEXT NOT NULL,
    geometry_refs TEXT NOT NULL,
    stl BLOB NOT NULL,
    sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS annotations (
    id TEXT PRIMARY KEY,
    preview_id TEXT NOT NULL REFERENCES previews(id),
    reference TEXT NOT NULL,
    text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    attempt_id TEXT NOT NULL REFERENCES attempts(id),
    preview_id TEXT REFERENCES previews(id),
    kind TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS previews_session ON previews(session_id);
CREATE INDEX IF NOT EXISTS annotations_preview ON annotations(preview_id);
CREATE INDEX IF NOT EXISTS events_session ON events(session_id,id);
CREATE TRIGGER IF NOT EXISTS immutable_preview_update BEFORE UPDATE ON previews
BEGIN SELECT RAISE(ABORT,'Previews are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_preview_delete BEFORE DELETE ON previews
BEGIN SELECT RAISE(ABORT,'Previews are immutable'); END;
CREATE TABLE IF NOT EXISTS preview_snapshots (
    preview_id TEXT PRIMARY KEY REFERENCES previews(id),
    cad_identity TEXT NOT NULL,
    manifest_sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshot_artifacts (
    preview_id TEXT NOT NULL REFERENCES preview_snapshots(preview_id),
    name TEXT NOT NULL,
    content BLOB NOT NULL,
    sha256 TEXT NOT NULL,
    media_type TEXT NOT NULL,
    PRIMARY KEY(preview_id,name)
);
CREATE TRIGGER IF NOT EXISTS immutable_snapshot_update BEFORE UPDATE ON preview_snapshots
BEGIN SELECT RAISE(ABORT,'Snapshot bindings are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_snapshot_delete BEFORE DELETE ON preview_snapshots
BEGIN SELECT RAISE(ABORT,'Snapshot bindings are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_artifact_update BEFORE UPDATE ON snapshot_artifacts
BEGIN SELECT RAISE(ABORT,'Snapshot artifacts are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_artifact_delete BEFORE DELETE ON snapshot_artifacts
BEGIN SELECT RAISE(ABORT,'Snapshot artifacts are immutable'); END;
CREATE TABLE IF NOT EXISTS model_approvals (
    id TEXT PRIMARY KEY,
    preview_id TEXT NOT NULL UNIQUE REFERENCES preview_snapshots(preview_id),
    manifest_sha256 TEXT NOT NULL,
    model_stl_sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS slice_jobs (
    id TEXT PRIMARY KEY,
    approval_id TEXT NOT NULL REFERENCES model_approvals(id),
    plan TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'running' CHECK(state IN ('running','ready','failed')),
    failure TEXT,
    receipt_sha256 TEXT,
    CHECK((state='running' AND failure IS NULL AND receipt_sha256 IS NULL)
       OR (state='ready' AND failure IS NULL AND receipt_sha256 IS NOT NULL)
       OR (state='failed' AND failure IS NOT NULL AND receipt_sha256 IS NULL))
);
CREATE TABLE IF NOT EXISTS slice_artifacts (
    slice_id TEXT NOT NULL REFERENCES slice_jobs(id),
    name TEXT NOT NULL,
    content BLOB NOT NULL,
    sha256 TEXT NOT NULL,
    PRIMARY KEY(slice_id,name)
);
CREATE TABLE IF NOT EXISTS slice_confirmations (
    id TEXT PRIMARY KEY,
    slice_id TEXT NOT NULL UNIQUE REFERENCES slice_jobs(id),
    receipt_sha256 TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS immutable_model_approval_update BEFORE UPDATE ON model_approvals
BEGIN SELECT RAISE(ABORT,'Model approvals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_model_approval_delete BEFORE DELETE ON model_approvals
BEGIN SELECT RAISE(ABORT,'Model approvals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS freeze_slice_job BEFORE UPDATE ON slice_jobs
WHEN OLD.state <> 'running' OR NEW.state = 'running' OR NEW.id <> OLD.id
  OR NEW.plan <> OLD.plan OR NEW.approval_id <> OLD.approval_id
BEGIN SELECT RAISE(ABORT,'Only a running job can settle'); END;
CREATE TRIGGER IF NOT EXISTS immutable_slice_job_delete BEFORE DELETE ON slice_jobs
BEGIN SELECT RAISE(ABORT,'Slice jobs cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS append_slice_artifact BEFORE INSERT ON slice_artifacts
WHEN (SELECT state FROM slice_jobs WHERE id=NEW.slice_id) <> 'running'
BEGIN SELECT RAISE(ABORT,'Slice job already settled'); END;
CREATE TRIGGER IF NOT EXISTS immutable_slice_artifact_update BEFORE UPDATE ON slice_artifacts
BEGIN SELECT RAISE(ABORT,'Slice artifacts are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_slice_artifact_delete BEFORE DELETE ON slice_artifacts
BEGIN SELECT RAISE(ABORT,'Slice artifacts are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_slice_confirmation_update BEFORE UPDATE ON slice_confirmations
BEGIN SELECT RAISE(ABORT,'Slice confirmations are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_slice_confirmation_delete BEFORE DELETE ON slice_confirmations
BEGIN SELECT RAISE(ABORT,'Slice confirmations are immutable'); END;
CREATE TABLE IF NOT EXISTS print_queue (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    confirmation_id TEXT NOT NULL UNIQUE REFERENCES slice_confirmations(id),
    binding TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    cancelled_at TEXT
);
CREATE TRIGGER IF NOT EXISTS freeze_print_queue BEFORE UPDATE ON print_queue
WHEN OLD.cancelled_at IS NOT NULL OR NEW.cancelled_at IS NULL
  OR NEW.sequence <> OLD.sequence OR NEW.id <> OLD.id
  OR NEW.confirmation_id <> OLD.confirmation_id OR NEW.binding <> OLD.binding
  OR NEW.created_at <> OLD.created_at
BEGIN SELECT RAISE(ABORT,'Only the first cancellation can change a queue item'); END;
CREATE TRIGGER IF NOT EXISTS immutable_print_queue_delete BEFORE DELETE ON print_queue
BEGIN SELECT RAISE(ABORT,'Queue history is immutable'); END;
CREATE TABLE IF NOT EXISTS conversation_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    submission_id TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    text TEXT NOT NULL,
    attachments TEXT NOT NULL,
    UNIQUE(session_id,submission_id)
);
CREATE INDEX IF NOT EXISTS conversation_messages_session ON conversation_messages(session_id,id);
CREATE TABLE IF NOT EXISTS local_releases (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    semver TEXT NOT NULL UNIQUE,
    preview_id TEXT NOT NULL REFERENCES preview_snapshots(preview_id),
    confirmation_id TEXT NOT NULL REFERENCES slice_confirmations(id),
    binding TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TRIGGER IF NOT EXISTS immutable_local_release_update BEFORE UPDATE ON local_releases
BEGIN SELECT RAISE(ABORT,'Published releases are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_local_release_delete BEFORE DELETE ON local_releases
BEGIN SELECT RAISE(ABORT,'Published releases are immutable'); END;
CREATE TABLE IF NOT EXISTS preview_supplements (
    preview_id TEXT NOT NULL REFERENCES preview_snapshots(preview_id),
    id TEXT NOT NULL,
    event_id INTEGER NOT NULL UNIQUE REFERENCES events(id),
    request_sha256 TEXT NOT NULL,
    content BLOB,
    sha256 TEXT,
    media_type TEXT,
    PRIMARY KEY(preview_id,id),
    CHECK((content IS NULL AND sha256 IS NULL AND media_type IS NULL)
       OR (content IS NOT NULL AND sha256 IS NOT NULL AND media_type IS NOT NULL AND media_type IN ('image/png','application/json')))
);
CREATE INDEX IF NOT EXISTS preview_supplements_submission ON preview_supplements(id);
CREATE TRIGGER IF NOT EXISTS immutable_preview_supplement_update BEFORE UPDATE ON preview_supplements
BEGIN SELECT RAISE(ABORT,'Preview supplements are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_preview_supplement_delete BEFORE DELETE ON preview_supplements
BEGIN SELECT RAISE(ABORT,'Preview supplements are immutable'); END;
CREATE TABLE IF NOT EXISTS preview_source_commits (
    preview_id TEXT PRIMARY KEY REFERENCES preview_snapshots(preview_id),
    commit_id TEXT NOT NULL CHECK(length(commit_id)=40 AND commit_id NOT GLOB '*[^0-9a-f]*')
);
CREATE TRIGGER IF NOT EXISTS immutable_preview_source_commit_update BEFORE UPDATE ON preview_source_commits
BEGIN SELECT RAISE(ABORT,'Preview source commits are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_preview_source_commit_delete BEFORE DELETE ON preview_source_commits
BEGIN SELECT RAISE(ABORT,'Preview source commits are immutable'); END;
CREATE TABLE IF NOT EXISTS source_branches (
    session_id TEXT PRIMARY KEY REFERENCES sessions(id),
    repository_uid TEXT NOT NULL REFERENCES sessions(model_uid),
    request_id TEXT UNIQUE,
    forked_from_session_id TEXT REFERENCES source_branches(session_id),
    forked_from_preview_id TEXT REFERENCES preview_source_commits(preview_id),
    forked_from_release_id TEXT REFERENCES local_releases(id),
    synced_commit_id TEXT CHECK(length(synced_commit_id)=40 AND synced_commit_id NOT GLOB '*[^0-9a-f]*'),
    CHECK((request_id IS NULL AND forked_from_session_id IS NULL
        AND forked_from_preview_id IS NULL AND forked_from_release_id IS NULL)
        OR (request_id IS NOT NULL AND forked_from_session_id IS NOT NULL AND forked_from_preview_id IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS source_branch_attempt_heads (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(id),
    expected_preview_id TEXT NOT NULL REFERENCES preview_source_commits(preview_id)
);
CREATE TABLE IF NOT EXISTS source_branch_preview_parents (
    preview_id TEXT PRIMARY KEY REFERENCES preview_snapshots(preview_id),
    parent_preview_id TEXT NOT NULL REFERENCES preview_source_commits(preview_id)
);
CREATE TRIGGER IF NOT EXISTS immutable_source_branch_parent_update BEFORE UPDATE ON source_branch_preview_parents
BEGIN SELECT RAISE(ABORT,'Source branch parents are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_source_branch_parent_delete BEFORE DELETE ON source_branch_preview_parents
BEGIN SELECT RAISE(ABORT,'Source branch parents are immutable'); END;
PRAGMA user_version=9;
