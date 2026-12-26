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
-- The job already freezes the approved preview and ordered plan. Keep the
-- request UUID and fixed preset selection separate from legacy job archives.
CREATE TABLE IF NOT EXISTS slice_submissions (
    submission_id TEXT PRIMARY KEY NOT NULL,
    slice_id TEXT NOT NULL UNIQUE REFERENCES slice_jobs(id),
    presets TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS immutable_slice_submission_update BEFORE UPDATE ON slice_submissions
BEGIN SELECT RAISE(ABORT,'Slice submissions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_slice_submission_delete BEFORE DELETE ON slice_submissions
BEGIN SELECT RAISE(ABORT,'Slice submissions are immutable'); END;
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
-- A project names its first session, without limiting its membership to one.
-- An old standalone session is deliberately not assigned a project on upgrade.
CREATE TABLE IF NOT EXISTS projects (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    default_session_id TEXT NOT NULL UNIQUE,
    start TEXT NOT NULL CHECK(json_valid(start)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    FOREIGN KEY(project_id,default_session_id)
        REFERENCES project_sessions(project_id,session_id) DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE IF NOT EXISTS project_sessions (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    session_id TEXT NOT NULL UNIQUE REFERENCES sessions(id),
    name TEXT,
    submission_id TEXT NOT NULL UNIQUE,
    UNIQUE(project_id,session_id)
);
CREATE INDEX IF NOT EXISTS project_session_order ON project_sessions(project_id,sequence);
CREATE TRIGGER IF NOT EXISTS immutable_project_update BEFORE UPDATE ON projects
BEGIN SELECT RAISE(ABORT,'Project origins are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_project_delete BEFORE DELETE ON projects
BEGIN SELECT RAISE(ABORT,'Projects cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS immutable_project_session_update BEFORE UPDATE ON project_sessions
BEGIN SELECT RAISE(ABORT,'Project membership is immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_project_session_delete BEFORE DELETE ON project_sessions
BEGIN SELECT RAISE(ABORT,'Project membership cannot be deleted'); END;
-- Only new, committed actions have a trustworthy clock. No historical backfill.
CREATE TABLE IF NOT EXISTS session_activity (
    session_id TEXT PRIMARY KEY REFERENCES sessions(id),
    created_at TEXT,
    last_active_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS session_created AFTER INSERT ON sessions
BEGIN
    INSERT INTO session_activity(session_id,created_at,last_active_at)
    VALUES(NEW.id,strftime('%Y-%m-%dT%H:%M:%fZ','now'),strftime('%Y-%m-%dT%H:%M:%fZ','now'));
END;
CREATE TRIGGER IF NOT EXISTS session_message_activity AFTER INSERT ON conversation_messages
BEGIN
    INSERT INTO session_activity(session_id,last_active_at)
    VALUES(NEW.session_id,strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    ON CONFLICT(session_id) DO UPDATE SET last_active_at=excluded.last_active_at;
END;
CREATE TRIGGER IF NOT EXISTS session_visible_event_activity AFTER INSERT ON events
WHEN NEW.kind='preview' OR (NEW.kind IN ('progress','supplement') AND json_type(NEW.payload,'$.message')='text')
BEGIN
    INSERT INTO session_activity(session_id,last_active_at)
    VALUES(NEW.session_id,strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    ON CONFLICT(session_id) DO UPDATE SET last_active_at=excluded.last_active_at;
END;
-- Each upload has one immutable version. A NULL content tombstone fences
-- late PUT retries, including a cancellation that reached the API first.
CREATE TABLE IF NOT EXISTS conversation_files (
    session_id TEXT NOT NULL REFERENCES sessions(id),
    file_id TEXT NOT NULL,
    version TEXT NOT NULL,
    sha256 TEXT,
    byte_length INTEGER,
    content BLOB,
    expires_at INTEGER NOT NULL DEFAULT (unixepoch()+86400),
    submission_id TEXT,
    PRIMARY KEY(session_id,file_id),
    UNIQUE(session_id,submission_id),
    FOREIGN KEY(session_id,submission_id) REFERENCES conversation_messages(session_id,submission_id),
    CHECK ((content IS NULL AND submission_id IS NULL) OR
           (content IS NOT NULL AND sha256 IS NOT NULL AND byte_length IS NOT NULL
            AND byte_length BETWEEN 1 AND 1048576 AND length(content)=byte_length))
);
CREATE INDEX IF NOT EXISTS pending_conversation_files ON conversation_files(session_id,expires_at)
    WHERE submission_id IS NULL AND content IS NOT NULL;
CREATE TRIGGER IF NOT EXISTS freeze_conversation_file BEFORE UPDATE ON conversation_files
WHEN OLD.submission_id IS NOT NULL OR OLD.content IS NULL OR
     NEW.session_id IS NOT OLD.session_id OR NEW.file_id IS NOT OLD.file_id OR
     NEW.version IS NOT OLD.version OR NEW.sha256 IS NOT OLD.sha256 OR
     NEW.byte_length IS NOT OLD.byte_length OR NEW.expires_at IS NOT OLD.expires_at OR
     (NEW.content IS NOT NULL AND NEW.content IS NOT OLD.content)
BEGIN SELECT RAISE(ABORT,'Conversation file version is immutable'); END;
CREATE TRIGGER IF NOT EXISTS keep_conversation_file BEFORE DELETE ON conversation_files
BEGIN SELECT RAISE(ABORT,'Conversation file identity is permanent'); END;
-- Store adds the v20 name column after validating this exact v19 DDL on v18 upgrades.

-- A message and its source dispatch are committed with the accepted attempt.
-- The immutable outcome makes retries independent of later focus/configuration.
CREATE TABLE IF NOT EXISTS conversation_source_inputs (
    message_id INTEGER PRIMARY KEY REFERENCES conversation_messages(id),
    context TEXT NOT NULL,
    outcome TEXT NOT NULL,
    attempt_id TEXT UNIQUE REFERENCES attempts(id)
);
CREATE TRIGGER IF NOT EXISTS immutable_conversation_source_update BEFORE UPDATE ON conversation_source_inputs
BEGIN SELECT RAISE(ABORT,'Message source outcomes are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_conversation_source_delete BEFORE DELETE ON conversation_source_inputs
BEGIN SELECT RAISE(ABORT,'Message source outcomes are immutable'); END;

-- Explicit HTTP user-operation records, bounded independently of Agent events.
CREATE TABLE IF NOT EXISTS feedback_actions (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    submission_id TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    record TEXT NOT NULL,
    byte_length INTEGER NOT NULL,
    UNIQUE(session_id,submission_id)
);
CREATE INDEX IF NOT EXISTS feedback_actions_session ON feedback_actions(session_id,sequence);
CREATE TABLE IF NOT EXISTS feedback_action_stats (
    session_id TEXT PRIMARY KEY REFERENCES sessions(id),
    evicted_count INTEGER NOT NULL DEFAULT 0,
    evicted_bytes INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS feedback_snapshots (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    submission_id TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    manifest TEXT NOT NULL,
    archive BLOB NOT NULL,
    archive_sha256 TEXT NOT NULL,
    UNIQUE(session_id,submission_id)
);
CREATE TRIGGER IF NOT EXISTS immutable_feedback_update BEFORE UPDATE ON feedback_snapshots
BEGIN SELECT RAISE(ABORT,'Feedback snapshots are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_feedback_delete BEFORE DELETE ON feedback_snapshots
BEGIN SELECT RAISE(ABORT,'Feedback snapshots are immutable'); END;

-- Capture-time bytes survive action eviction and later history/version changes.
CREATE TABLE IF NOT EXISTS feedback_captures (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    submission_id TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    manifest TEXT NOT NULL,
    manifest_sha256 TEXT NOT NULL,
    UNIQUE(session_id,submission_id)
);
-- Compact, charged identities prevent discarded creation requests from reviving.
-- No FK to feedback_captures: the live capture is removed in the same transaction.
CREATE TABLE IF NOT EXISTS feedback_capture_discards (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    submission_id TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    UNIQUE(session_id,submission_id)
);
CREATE TRIGGER IF NOT EXISTS immutable_feedback_capture_discard_update BEFORE UPDATE ON feedback_capture_discards
BEGIN SELECT RAISE(ABORT,'Feedback discard identities are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_feedback_capture_discard_delete BEFORE DELETE ON feedback_capture_discards
BEGIN SELECT RAISE(ABORT,'Feedback discard identities are immutable'); END;
CREATE TRIGGER IF NOT EXISTS discarded_feedback_capture_insert BEFORE INSERT ON feedback_captures
WHEN EXISTS (SELECT 1 FROM feedback_capture_discards d
    WHERE d.id=NEW.id OR (d.session_id=NEW.session_id AND d.submission_id=NEW.submission_id))
BEGIN SELECT RAISE(ABORT,'Discarded feedback captures cannot be recreated'); END;
CREATE TABLE IF NOT EXISTS feedback_capture_files (
    capture_id TEXT NOT NULL REFERENCES feedback_captures(id),
    name TEXT NOT NULL,
    content BLOB NOT NULL,
    sha256 TEXT NOT NULL,
    media_type TEXT NOT NULL,
    PRIMARY KEY(capture_id,name)
);
-- The API additionally verifies each same-session archive against its manifest.
CREATE TRIGGER IF NOT EXISTS guarded_feedback_capture_discard_insert BEFORE INSERT ON feedback_capture_discards
WHEN NOT EXISTS (SELECT 1 FROM feedback_captures c
    WHERE c.id=NEW.id AND c.session_id=NEW.session_id
        AND c.submission_id=NEW.submission_id AND c.request_sha256=NEW.request_sha256
      AND CASE WHEN json_valid(c.manifest)
          THEN json_extract(c.manifest,'$.discard_policy')='explicit_unexported/v1' ELSE 0 END
      AND NOT EXISTS (SELECT 1 FROM feedback_snapshots s WHERE s.session_id=c.session_id
          AND CASE
              WHEN NOT json_valid(s.manifest) THEN 1
              WHEN json_type(s.manifest) IS NOT 'object' THEN 1
              WHEN json_extract(s.manifest,'$.schema') IS NOT 'workbench-feedback/v1' THEN 1
              WHEN json_extract(s.manifest,'$.id') IS NOT s.id THEN 1
              WHEN json_extract(s.manifest,'$.scope.session_id') IS NOT s.session_id THEN 1
              WHEN json_type(s.manifest,'$.capture') IS NULL THEN 0
              WHEN json_type(s.manifest,'$.capture') IS NOT 'object' THEN 1
              WHEN json_type(s.manifest,'$.capture.id') IS NOT 'text' THEN 1
              ELSE json_extract(s.manifest,'$.capture.id')=c.id
          END))
BEGIN SELECT RAISE(ABORT,'Only an explicitly discardable unexported capture can be discarded'); END;
CREATE TRIGGER IF NOT EXISTS immutable_feedback_capture_update BEFORE UPDATE ON feedback_captures
BEGIN SELECT RAISE(ABORT,'Feedback captures are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_feedback_capture_delete BEFORE DELETE ON feedback_captures
WHEN NOT EXISTS (SELECT 1 FROM feedback_captures c JOIN feedback_capture_discards d ON d.id=c.id AND d.session_id=c.session_id
        AND d.submission_id=c.submission_id AND d.request_sha256=c.request_sha256
    WHERE c.id=OLD.id
      AND CASE WHEN json_valid(c.manifest)
          THEN json_extract(c.manifest,'$.discard_policy')='explicit_unexported/v1' ELSE 0 END
      AND NOT EXISTS (SELECT 1 FROM feedback_snapshots s WHERE s.session_id=c.session_id
          AND CASE
              WHEN NOT json_valid(s.manifest) THEN 1
              WHEN json_type(s.manifest) IS NOT 'object' THEN 1
              WHEN json_extract(s.manifest,'$.schema') IS NOT 'workbench-feedback/v1' THEN 1
              WHEN json_extract(s.manifest,'$.id') IS NOT s.id THEN 1
              WHEN json_extract(s.manifest,'$.scope.session_id') IS NOT s.session_id THEN 1
              WHEN json_type(s.manifest,'$.capture') IS NULL THEN 0
              WHEN json_type(s.manifest,'$.capture') IS NOT 'object' THEN 1
              WHEN json_type(s.manifest,'$.capture.id') IS NOT 'text' THEN 1
              ELSE json_extract(s.manifest,'$.capture.id')=c.id
          END))
BEGIN SELECT RAISE(ABORT,'Feedback captures are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_feedback_capture_file_update BEFORE UPDATE ON feedback_capture_files
BEGIN SELECT RAISE(ABORT,'Feedback capture files are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_feedback_capture_file_delete BEFORE DELETE ON feedback_capture_files
WHEN NOT EXISTS (SELECT 1 FROM feedback_captures c JOIN feedback_capture_discards d ON d.id=c.id AND d.session_id=c.session_id
        AND d.submission_id=c.submission_id AND d.request_sha256=c.request_sha256
    WHERE c.id=OLD.capture_id
      AND CASE WHEN json_valid(c.manifest)
          THEN json_extract(c.manifest,'$.discard_policy')='explicit_unexported/v1' ELSE 0 END
      AND NOT EXISTS (SELECT 1 FROM feedback_snapshots s WHERE s.session_id=c.session_id
          AND CASE
              WHEN NOT json_valid(s.manifest) THEN 1
              WHEN json_type(s.manifest) IS NOT 'object' THEN 1
              WHEN json_extract(s.manifest,'$.schema') IS NOT 'workbench-feedback/v1' THEN 1
              WHEN json_extract(s.manifest,'$.id') IS NOT s.id THEN 1
              WHEN json_extract(s.manifest,'$.scope.session_id') IS NOT s.session_id THEN 1
              WHEN json_type(s.manifest,'$.capture') IS NULL THEN 0
              WHEN json_type(s.manifest,'$.capture') IS NOT 'object' THEN 1
              WHEN json_type(s.manifest,'$.capture.id') IS NOT 'text' THEN 1
              ELSE json_extract(s.manifest,'$.capture.id')=c.id
          END))
BEGIN SELECT RAISE(ABORT,'Feedback capture files are immutable'); END;

-- Explicit user rasters are local to one frozen capture, never implicit export members.
CREATE TABLE IF NOT EXISTS feedback_images (
    id TEXT PRIMARY KEY,
    capture_id TEXT NOT NULL REFERENCES feedback_captures(id),
    submission_id TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    alt TEXT NOT NULL,
    content BLOB NOT NULL,
    sha256 TEXT NOT NULL,
    media_type TEXT NOT NULL CHECK(media_type='image/png'),
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    UNIQUE(capture_id,submission_id)
);
CREATE TRIGGER IF NOT EXISTS immutable_feedback_image_update BEFORE UPDATE ON feedback_images
BEGIN SELECT RAISE(ABORT,'Feedback images are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_feedback_image_delete BEFORE DELETE ON feedback_images
WHEN NOT EXISTS (SELECT 1 FROM feedback_captures c JOIN feedback_capture_discards d ON d.id=c.id AND d.session_id=c.session_id
        AND d.submission_id=c.submission_id AND d.request_sha256=c.request_sha256
    WHERE c.id=OLD.capture_id
      AND CASE WHEN json_valid(c.manifest)
          THEN json_extract(c.manifest,'$.discard_policy')='explicit_unexported/v1' ELSE 0 END
      AND NOT EXISTS (SELECT 1 FROM feedback_snapshots s WHERE s.session_id=c.session_id
          AND CASE
              WHEN NOT json_valid(s.manifest) THEN 1
              WHEN json_type(s.manifest) IS NOT 'object' THEN 1
              WHEN json_extract(s.manifest,'$.schema') IS NOT 'workbench-feedback/v1' THEN 1
              WHEN json_extract(s.manifest,'$.id') IS NOT s.id THEN 1
              WHEN json_extract(s.manifest,'$.scope.session_id') IS NOT s.session_id THEN 1
              WHEN json_type(s.manifest,'$.capture') IS NULL THEN 0
              WHEN json_type(s.manifest,'$.capture') IS NOT 'object' THEN 1
              WHEN json_type(s.manifest,'$.capture.id') IS NOT 'text' THEN 1
              ELSE json_extract(s.manifest,'$.capture.id')=c.id
          END))
BEGIN SELECT RAISE(ABORT,'Feedback images are immutable'); END;

-- One administrator-set budget per local data directory; usage is measured from rows.
CREATE TABLE IF NOT EXISTS feedback_budget_settings (
    id INTEGER PRIMARY KEY CHECK(id=1),
    max_bytes INTEGER NOT NULL CHECK(max_bytes>0),
    accounting_version INTEGER NOT NULL CHECK(accounting_version=1)
);

-- Explicit socketless fixture worker. Claims never expire or silently transfer.
CREATE TABLE IF NOT EXISTS remote_worker_owner (
    id INTEGER PRIMARY KEY CHECK(id=1),
    worker_id TEXT NOT NULL UNIQUE
);
CREATE TRIGGER IF NOT EXISTS immutable_remote_worker_owner_update BEFORE UPDATE ON remote_worker_owner
BEGIN SELECT RAISE(ABORT,'Worker ownership is immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_remote_worker_owner_delete BEFORE DELETE ON remote_worker_owner
BEGIN SELECT RAISE(ABORT,'Worker ownership is immutable'); END;
CREATE TABLE IF NOT EXISTS remote_worker_jobs (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(id),
    kind TEXT NOT NULL CHECK(kind IN ('manual_recess','frozen_step','initial_square_washer','initial_rect_pocket','washer_hole')),
    state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN ('queued','claimed','settled')),
    worker_id TEXT,
    step_sha256 TEXT,
    step_size INTEGER,
    step_bytes BLOB,
    cancelled INTEGER NOT NULL DEFAULT 0 CHECK(cancelled IN (0,1)),
    CHECK((kind IN ('manual_recess','initial_square_washer','initial_rect_pocket','washer_hole') AND step_sha256 IS NULL AND step_size IS NULL
           AND step_bytes IS NULL AND cancelled=0)
       OR (kind='frozen_step' AND step_sha256 IS NOT NULL AND length(step_sha256)=64
           AND step_size IS NOT NULL AND step_size BETWEEN 1 AND 524288
           AND (step_bytes IS NULL OR length(step_bytes)=step_size)
           AND (state!='queued' OR step_bytes IS NOT NULL)
           AND (state!='settled' OR step_bytes IS NULL))),
    CHECK((state='queued' AND worker_id IS NULL) OR state='settled' OR
          (state='claimed' AND worker_id IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS one_claimed_remote_worker_job
    ON remote_worker_jobs(state) WHERE state='claimed';

-- Reserve the existing single slot and insert this row in the same transaction.
-- NULL means no permission to start. A pre-protocol claim has no row at all
-- and must be treated as potentially executing, never as a fresh reservation.
CREATE TABLE IF NOT EXISTS remote_worker_reservations (
    attempt_id TEXT NOT NULL PRIMARY KEY REFERENCES remote_worker_jobs(attempt_id),
    journal_id TEXT UNIQUE
);

-- The question stays completed. A click starts a distinct, single-use build.
CREATE TABLE IF NOT EXISTS parameter_proposals (
    question_id TEXT NOT NULL PRIMARY KEY REFERENCES attempts(id),
    proposal_id TEXT NOT NULL UNIQUE,
    plan TEXT NOT NULL CHECK(json_valid(plan))
);
CREATE TRIGGER IF NOT EXISTS immutable_parameter_proposal_update BEFORE UPDATE ON parameter_proposals
BEGIN SELECT RAISE(ABORT,'Parameter proposals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_parameter_proposal_delete BEFORE DELETE ON parameter_proposals
BEGIN SELECT RAISE(ABORT,'Parameter proposals are immutable'); END;
CREATE TABLE IF NOT EXISTS parameter_confirmations (
    proposal_id TEXT NOT NULL PRIMARY KEY REFERENCES parameter_proposals(proposal_id),
    submission_id TEXT NOT NULL UNIQUE,
    attempt_id TEXT NOT NULL UNIQUE REFERENCES remote_worker_jobs(attempt_id)
);
CREATE TRIGGER IF NOT EXISTS immutable_parameter_confirmation_update BEFORE UPDATE ON parameter_confirmations
BEGIN SELECT RAISE(ABORT,'Parameter confirmations are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_parameter_confirmation_delete BEFORE DELETE ON parameter_confirmations
BEGIN SELECT RAISE(ABORT,'Parameter confirmations are immutable'); END;

-- The receipt and frozen selection are immutable. Only the separate, internal
-- trial state moves. No attempt, worker job, approval or current preview is made.
CREATE TABLE IF NOT EXISTS pcb_trials (
    message_id INTEGER PRIMARY KEY REFERENCES conversation_source_inputs(message_id),
    request_id TEXT NOT NULL UNIQUE,
    project_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    root_message_id INTEGER NOT NULL REFERENCES pcb_trials(message_id),
    reply_to TEXT UNIQUE REFERENCES pcb_trials(request_id),
    inspection TEXT NOT NULL CHECK(json_valid(inspection)),
    intent TEXT NOT NULL CHECK(json_valid(intent)),
    status TEXT NOT NULL CHECK(status IN ('awaiting_input','queued','running','preview_only','rejected')),
    result TEXT CHECK(result IS NULL OR json_valid(result)),
    FOREIGN KEY(project_id,session_id) REFERENCES project_sessions(project_id,session_id),
    CHECK((reply_to IS NULL AND root_message_id=message_id)
       OR (reply_to IS NOT NULL AND root_message_id<message_id)),
    CHECK((result IS NOT NULL) = (status IN ('preview_only','rejected')))
);
CREATE INDEX IF NOT EXISTS pcb_trial_session ON pcb_trials(session_id,message_id);
CREATE TRIGGER IF NOT EXISTS freeze_pcb_message BEFORE UPDATE ON conversation_messages
WHEN EXISTS (SELECT 1 FROM pcb_trials WHERE message_id=OLD.id)
BEGIN SELECT RAISE(ABORT,'The original PCB message and saved point are immutable'); END;
CREATE TRIGGER IF NOT EXISTS freeze_pcb_trial BEFORE UPDATE ON pcb_trials
WHEN NEW.message_id IS NOT OLD.message_id OR NEW.request_id IS NOT OLD.request_id
  OR NEW.project_id IS NOT OLD.project_id OR NEW.session_id IS NOT OLD.session_id
  OR NEW.root_message_id IS NOT OLD.root_message_id OR NEW.reply_to IS NOT OLD.reply_to
  OR NEW.inspection IS NOT OLD.inspection OR NEW.intent IS NOT OLD.intent
  OR NOT ((OLD.status='queued' AND NEW.status='running')
       OR (OLD.status='running' AND NEW.status='preview_only')
       OR (OLD.status IN ('awaiting_input','queued','running') AND NEW.status='rejected'))
BEGIN SELECT RAISE(ABORT,'Invalid PCB trial transition'); END;
CREATE TRIGGER IF NOT EXISTS keep_pcb_trial BEFORE DELETE ON pcb_trials
BEGIN SELECT RAISE(ABORT,'Trial receipts are immutable'); END;
CREATE UNIQUE INDEX IF NOT EXISTS one_running_pcb_trial ON pcb_trials(project_id) WHERE status='running';

-- Separate immutable review bytes. No FK into previews / model_approvals.
CREATE TABLE IF NOT EXISTS pcb_trial_artifacts (
    request_id TEXT NOT NULL REFERENCES pcb_trials(request_id),
    candidate_id TEXT NOT NULL,
    name TEXT NOT NULL CHECK(name IN ('model.stl','model.glb','model.brep','geometry-index.json')),
    sha256 TEXT NOT NULL CHECK(length(sha256)=64),
    content BLOB NOT NULL CHECK(length(content)>0 AND length(content)<=4194304),
    PRIMARY KEY(request_id,name)
);
CREATE TRIGGER IF NOT EXISTS freeze_pcb_artifact BEFORE UPDATE ON pcb_trial_artifacts
BEGIN SELECT RAISE(ABORT,'PCB review artifacts are immutable'); END;
CREATE TRIGGER IF NOT EXISTS keep_pcb_artifact BEFORE DELETE ON pcb_trial_artifacts
BEGIN SELECT RAISE(ABORT,'PCB review artifacts are immutable'); END;

-- The conversation predecessor is unique and adjacent. A geometric parent is
-- reusable and may be older than other completed trials in this session.
CREATE TABLE IF NOT EXISTS pcb_trial_lineage (
    request_id TEXT NOT NULL PRIMARY KEY REFERENCES pcb_trials(request_id),
    root_id TEXT NOT NULL REFERENCES previews(id),
    parent_request_id TEXT REFERENCES pcb_trials(request_id),
    parent_id TEXT NOT NULL,
    parent_manifest_sha256 TEXT NOT NULL CHECK(length(parent_manifest_sha256)=64),
    before_mm REAL NOT NULL CHECK(before_mm BETWEEN 12 AND 20),
    step_mm REAL,
    after_mm REAL,
    total_mm REAL,
    decision TEXT NOT NULL CHECK(json_valid(decision) AND json_type(decision,'$.kind') IS 'text'),
    CHECK((parent_request_id IS NULL AND parent_id=root_id AND before_mm=20)
       OR (parent_request_id IS NOT NULL AND parent_id<>root_id AND request_id<>parent_request_id
           AND before_mm<20)),
    CHECK((json_extract(decision,'$.kind')='edit' AND step_mm IS NOT NULL AND after_mm IS NOT NULL
           AND total_mm IS NOT NULL AND after_mm BETWEEN 12 AND 20 AND step_mm<0
           AND abs(before_mm+step_mm-after_mm)<0.000001 AND abs(after_mm-20-total_mm)<0.000001)
       OR (json_extract(decision,'$.kind') IN ('ask','reject') AND step_mm IS NULL
           AND after_mm IS NULL AND total_mm IS NULL))
);
CREATE TRIGGER IF NOT EXISTS freeze_pcb_lineage BEFORE UPDATE ON pcb_trial_lineage
BEGIN SELECT RAISE(ABORT,'PCB sources and decisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS keep_pcb_lineage BEFORE DELETE ON pcb_trial_lineage
BEGIN SELECT RAISE(ABORT,'PCB sources and decisions are immutable'); END;

-- R1 supports only an increase from the selected 10 mm original. Its
-- immutable decision needs no candidate parent or PCB clearance fields.
-- Keep the existing BoardX constraints and installed history unchanged.
CREATE TABLE IF NOT EXISTS r1_trial_lineage (
    request_id TEXT NOT NULL PRIMARY KEY REFERENCES pcb_trials(request_id),
    root_id TEXT NOT NULL REFERENCES previews(id),
    root_manifest_sha256 TEXT NOT NULL CHECK(length(root_manifest_sha256)=64),
    step_mm REAL,
    after_mm REAL,
    decision TEXT NOT NULL CHECK(json_valid(decision) AND json_type(decision,'$.kind') IS 'text'),
    CHECK((json_extract(decision,'$.kind')='edit'
           AND json_extract(decision,'$.driver_id') IS 'Left.Height'
           AND json_extract(decision,'$.op') IS 'add'
           AND json_extract(decision,'$.operand_mm') IS step_mm
           AND step_mm IS NOT NULL AND step_mm>0 AND step_mm<=1
           AND after_mm IS NOT NULL AND abs(10+step_mm-after_mm)<0.000001)
       OR (json_extract(decision,'$.kind') IN ('ask','reject')
           AND step_mm IS NULL AND after_mm IS NULL))
);
CREATE TRIGGER IF NOT EXISTS freeze_r1_lineage BEFORE UPDATE ON r1_trial_lineage
BEGIN SELECT RAISE(ABORT,'R1 sources and decisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS keep_r1_lineage BEFORE DELETE ON r1_trial_lineage
BEGIN SELECT RAISE(ABORT,'R1 sources and decisions are immutable'); END;

-- A root-only Pocket.Length increase in hundredths of a millimetre.
-- Keep the two installed drivers' bounds and their historical rows intact.
CREATE TABLE IF NOT EXISTS pocket_trial_lineage (
    request_id TEXT NOT NULL PRIMARY KEY REFERENCES pcb_trials(request_id),
    root_id TEXT NOT NULL REFERENCES previews(id),
    root_manifest_sha256 TEXT NOT NULL CHECK(length(root_manifest_sha256)=64),
    step_mm REAL,
    after_mm REAL,
    decision TEXT NOT NULL CHECK(json_valid(decision) AND json_type(decision,'$.kind') IS 'text'),
    CHECK((json_extract(decision,'$.kind')='edit'
           AND json_extract(decision,'$.driver_id') IS 'Pocket.Length'
           AND json_extract(decision,'$.op') IS 'add'
           AND json_extract(decision,'$.operand_mm') IS step_mm
           AND step_mm IS NOT NULL AND step_mm>0 AND step_mm<=2 AND step_mm=round(step_mm,2)
           AND after_mm IS NOT NULL AND after_mm=round(15+step_mm,2))
       OR (json_extract(decision,'$.kind') IN ('ask','reject')
           AND step_mm IS NULL AND after_mm IS NULL))
);
CREATE TRIGGER IF NOT EXISTS freeze_pocket_lineage BEFORE UPDATE ON pocket_trial_lineage
BEGIN SELECT RAISE(ABORT,'Pocket sources and decisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS keep_pocket_lineage BEFORE DELETE ON pocket_trial_lineage
BEGIN SELECT RAISE(ABORT,'Pocket sources and decisions are immutable'); END;

-- A send can outlive the HTTP connection or die after the remote endpoint
-- received its request. Never lease, delete or reclaim an unresolved call.
CREATE TABLE IF NOT EXISTS selected_provider_calls (
    session_id TEXT NOT NULL REFERENCES sessions(id),
    submission_id TEXT NOT NULL,
    request_sha256 TEXT NOT NULL CHECK(length(request_sha256)=64),
    request_id TEXT NOT NULL UNIQUE,
    generation_sha256 TEXT NOT NULL CHECK(length(generation_sha256)=64),
    preceding_message_id INTEGER NOT NULL,
    outcome TEXT NOT NULL DEFAULT 'reserved' CHECK(outcome IN (
        'reserved','committed','unknown','network','timeout','authentication',
        'refused','format','limit','incomplete','denied','changed','stale',
        'invalid','unsupported','unavailable')),
    PRIMARY KEY(session_id,submission_id)
);
CREATE TRIGGER IF NOT EXISTS freeze_selected_provider_call BEFORE UPDATE ON selected_provider_calls
WHEN OLD.outcome != 'reserved' OR NEW.outcome = 'reserved'
    OR NEW.session_id IS NOT OLD.session_id OR NEW.submission_id IS NOT OLD.submission_id
    OR NEW.request_sha256 IS NOT OLD.request_sha256 OR NEW.request_id IS NOT OLD.request_id
    OR NEW.generation_sha256 IS NOT OLD.generation_sha256
    OR NEW.preceding_message_id IS NOT OLD.preceding_message_id
BEGIN SELECT RAISE(ABORT,'A selected proposal can settle only once'); END;
CREATE TRIGGER IF NOT EXISTS keep_selected_provider_call BEFORE DELETE ON selected_provider_calls
BEGIN SELECT RAISE(ABORT,'A selected proposal cannot be reclaimed'); END;

-- A private selection grants no formal model approval or printing authority.
CREATE TABLE IF NOT EXISTS pcb_trial_confirmations (
    request_id TEXT NOT NULL PRIMARY KEY REFERENCES pcb_trials(request_id),
    project_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    receipt TEXT NOT NULL CHECK(json_valid(receipt)
        AND json_extract(receipt,'$.request_id') IS request_id
        AND json_extract(receipt,'$.session_id') IS session_id
        AND json_extract(receipt,'$.project_id') IS project_id
        AND json_extract(receipt,'$.submission_id') IS submission_id
        AND json_extract(receipt,'$.status') IS 'confirmed'),
    UNIQUE(session_id,submission_id),
    FOREIGN KEY(project_id,session_id) REFERENCES project_sessions(project_id,session_id)
);
CREATE TRIGGER IF NOT EXISTS freeze_pcb_confirmation BEFORE UPDATE ON pcb_trial_confirmations
BEGIN SELECT RAISE(ABORT,'PCB selections are immutable'); END;
CREATE TRIGGER IF NOT EXISTS keep_pcb_confirmation BEFORE DELETE ON pcb_trial_confirmations
BEGIN SELECT RAISE(ABORT,'PCB selections are immutable'); END;

-- A local document crosses the private channel once. Never store the original
-- bytes, the file name, or the credential. A pending row survives a crash.
CREATE TABLE IF NOT EXISTS selected_imports (
    project_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    request_id TEXT NOT NULL UNIQUE,
    input_sha256 TEXT NOT NULL CHECK(length(input_sha256)=64),
    state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','rejected','ready')),
    root_id TEXT UNIQUE REFERENCES previews(id),
    registration TEXT CHECK(registration IS NULL OR json_valid(registration)),
    PRIMARY KEY (session_id,submission_id),
    FOREIGN KEY (project_id,session_id) REFERENCES project_sessions(project_id,session_id),
    CHECK ((state='ready')=(root_id IS NOT NULL) AND (state='ready')=(registration IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS one_selected_root ON selected_imports(session_id)
    WHERE state IN ('pending','ready');
CREATE TRIGGER IF NOT EXISTS freeze_selected_import BEFORE UPDATE ON selected_imports
WHEN OLD.state!='pending' OR NEW.state='pending'
  OR NEW.project_id IS NOT OLD.project_id OR NEW.session_id IS NOT OLD.session_id
  OR NEW.submission_id IS NOT OLD.submission_id OR NEW.request_id IS NOT OLD.request_id
  OR NEW.input_sha256 IS NOT OLD.input_sha256
BEGIN SELECT RAISE(ABORT,'Cannot replace a selected import'); END;
CREATE TRIGGER IF NOT EXISTS keep_selected_import BEFORE DELETE ON selected_imports
BEGIN SELECT RAISE(ABORT,'Cannot reclaim a selected import'); END;

-- Dynamic blind pockets have their own immutable hundredths-of-a-mm bounds.
-- The original public Pocket, R1 and PCB ledgers retain their old constraints.
CREATE TABLE IF NOT EXISTS rect_pocket_lineage (
    request_id TEXT NOT NULL PRIMARY KEY REFERENCES pcb_trials(request_id),
    root_id TEXT NOT NULL REFERENCES selected_imports(root_id),
    root_manifest_sha256 TEXT NOT NULL CHECK(length(root_manifest_sha256)=64),
    before100 INTEGER NOT NULL CHECK(typeof(before100)='integer' AND before100>=10),
    maximum100 INTEGER NOT NULL CHECK(typeof(maximum100)='integer' AND maximum100 BETWEEN 200 AND 4900 AND before100<maximum100),
    step100 INTEGER,
    after100 INTEGER,
    decision TEXT NOT NULL CHECK(json_valid(decision) AND json_type(decision,'$.kind') IS 'text'),
    CHECK((json_extract(decision,'$.kind')='edit'
           AND json_extract(decision,'$.driver_id') IS 'Pocket.Length'
           AND json_extract(decision,'$.op') IS 'add'
           AND typeof(step100)='integer' AND step100>0
           AND json_extract(decision,'$.operand_mm') IS step100/100.0
           AND typeof(after100)='integer' AND after100=before100+step100 AND after100<=maximum100)
       OR (json_extract(decision,'$.kind') IN ('ask','reject')
           AND step100 IS NULL AND after100 IS NULL))
);
CREATE TRIGGER IF NOT EXISTS freeze_rect_pocket_lineage BEFORE UPDATE ON rect_pocket_lineage
BEGIN SELECT RAISE(ABORT,'The imported pocket decision is immutable'); END;
CREATE TRIGGER IF NOT EXISTS keep_rect_pocket_lineage BEFORE DELETE ON rect_pocket_lineage
BEGIN SELECT RAISE(ABORT,'The imported pocket decision is immutable'); END;

-- Original, bounded evidence for an imported pocket child. No name-based
-- lookup, filesystem path or legacy backfill. Keep the four review types
-- and the ordinary preview/approval namespaces independent.
CREATE TABLE IF NOT EXISTS pcb_trial_native_files (
    request_id TEXT NOT NULL PRIMARY KEY REFERENCES pcb_trials(request_id),
    candidate_id TEXT NOT NULL CHECK(length(candidate_id)=72
        AND substr(candidate_id,1,8)='preview-' AND substr(candidate_id,9) NOT GLOB '*[^0-9a-f]*'),
    manifest_sha256 TEXT NOT NULL CHECK(length(manifest_sha256)=64 AND manifest_sha256 NOT GLOB '*[^0-9a-f]*'),
    manifest BLOB NOT NULL CHECK(typeof(manifest)='blob' AND length(manifest) BETWEEN 1 AND 65536),
    sha256 TEXT NOT NULL CHECK(length(sha256)=64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
    content BLOB NOT NULL CHECK(typeof(content)='blob' AND length(content) BETWEEN 1 AND 32768)
);
CREATE TRIGGER IF NOT EXISTS register_pcb_native BEFORE INSERT ON pcb_trial_native_files
WHEN EXISTS(SELECT 1 FROM pcb_trial_native_files WHERE request_id=NEW.request_id)
  OR NOT EXISTS(SELECT 1 FROM pcb_trials t JOIN rect_pocket_lineage l USING(request_id)
                WHERE t.request_id=NEW.request_id AND t.status='running' AND l.after100 IS NOT NULL)
  OR (SELECT count(*) FROM pcb_trial_artifacts
      WHERE request_id=NEW.request_id AND candidate_id=NEW.candidate_id)<>4
BEGIN SELECT RAISE(ABORT,'Expected a new pocket child registration'); END;
CREATE TRIGGER IF NOT EXISTS freeze_pcb_native BEFORE UPDATE ON pcb_trial_native_files
BEGIN SELECT RAISE(ABORT,'Native pocket files are immutable'); END;
CREATE TRIGGER IF NOT EXISTS keep_pcb_native BEFORE DELETE ON pcb_trial_native_files
BEGIN SELECT RAISE(ABORT,'Native pocket files are immutable'); END;

-- A question, a direct edit and an answer all name the same kind of
-- geometric parent. Only an answer also points at a conversation question.
CREATE TABLE IF NOT EXISTS rect_pocket_parents (
    request_id TEXT NOT NULL PRIMARY KEY REFERENCES rect_pocket_lineage(request_id),
    parent_request_id TEXT NOT NULL REFERENCES pcb_trial_confirmations(request_id),
    parent_id TEXT NOT NULL,
    parent_manifest_sha256 TEXT NOT NULL,
    parent_native_sha256 TEXT NOT NULL,
    confirmation_id TEXT NOT NULL,
    CHECK(request_id<>parent_request_id)
);
CREATE TRIGGER IF NOT EXISTS register_rect_pocket_parent BEFORE INSERT ON rect_pocket_parents
WHEN EXISTS(SELECT 1 FROM rect_pocket_parents
            WHERE request_id=NEW.request_id)
 OR NOT EXISTS(
    SELECT 1 FROM pcb_trials q JOIN rect_pocket_lineage e ON e.request_id=q.request_id
    JOIN pcb_trials p ON p.request_id=NEW.parent_request_id
    JOIN rect_pocket_lineage a ON a.request_id=p.request_id
    JOIN pcb_trial_native_files n ON n.request_id=p.request_id
    JOIN pcb_trial_confirmations c ON c.request_id=p.request_id
    WHERE q.request_id=NEW.request_id
      AND p.status='preview_only' AND p.message_id<q.root_message_id
      AND p.project_id=q.project_id AND p.session_id=q.session_id AND p.inspection=q.inspection
      AND a.root_id=e.root_id AND a.root_manifest_sha256=e.root_manifest_sha256
      AND a.after100=e.before100 AND a.maximum100=e.maximum100
      AND (
        (q.status='awaiting_input' AND q.reply_to IS NULL
         AND e.step100 IS NULL AND e.after100 IS NULL
         AND json_extract(e.decision,'$.kind')='ask'
         AND json_type(e.decision,'$.missing')='array'
         AND json_extract(e.decision,'$.missing')=json_array('operand_mm'))
        OR (q.status='queued' AND e.after100 IS NOT NULL AND json_extract(e.decision,'$.kind')='edit'
            AND (q.reply_to IS NULL OR EXISTS(
                SELECT 1 FROM pcb_trials h
                JOIN rect_pocket_lineage l ON l.request_id=h.request_id
                JOIN rect_pocket_parents hp ON hp.request_id=h.request_id
                WHERE h.request_id=q.reply_to AND h.message_id=q.root_message_id
                  AND h.reply_to IS NULL AND h.status='awaiting_input'
                  AND h.session_id=q.session_id AND h.project_id=q.project_id
                  AND h.inspection=q.inspection
                  AND json_extract(h.intent,'$.selected')=json_extract(q.intent,'$.selected')
                  AND l.root_id=e.root_id AND l.root_manifest_sha256=e.root_manifest_sha256
                  AND l.before100=e.before100 AND l.maximum100=e.maximum100
                  AND l.step100 IS NULL AND l.after100 IS NULL
                  AND json_extract(l.decision,'$.kind')='ask'
                  AND json_type(l.decision,'$.missing')='array'
                  AND json_extract(l.decision,'$.missing')=json_array('operand_mm')
                  AND hp.parent_request_id=NEW.parent_request_id AND hp.parent_id=NEW.parent_id
                  AND hp.parent_manifest_sha256=NEW.parent_manifest_sha256
                  AND hp.parent_native_sha256=NEW.parent_native_sha256 AND hp.confirmation_id=NEW.confirmation_id
                  AND NOT EXISTS(SELECT 1 FROM conversation_messages m WHERE m.session_id=q.session_id
                                 AND m.id>h.message_id AND m.id<q.message_id)
            )))
      )
      AND n.candidate_id=NEW.parent_id AND n.manifest_sha256=NEW.parent_manifest_sha256
      AND n.sha256=NEW.parent_native_sha256
      AND c.project_id=p.project_id AND c.session_id=p.session_id
      AND json_extract(c.receipt,'$.confirmation_id')=NEW.confirmation_id
      AND json_extract(c.receipt,'$.candidate_id')=NEW.parent_id
      AND json_extract(c.receipt,'$.manifest_sha256')=NEW.parent_manifest_sha256)
BEGIN SELECT RAISE(ABORT,'Expected a confirmed pocket parent'); END;
CREATE TRIGGER IF NOT EXISTS freeze_rect_pocket_parent BEFORE UPDATE ON rect_pocket_parents
BEGIN SELECT RAISE(ABORT,'Pocket parents are immutable'); END;
CREATE TRIGGER IF NOT EXISTS keep_rect_pocket_parent BEFORE DELETE ON rect_pocket_parents
BEGIN SELECT RAISE(ABORT,'Pocket parents are immutable'); END;
