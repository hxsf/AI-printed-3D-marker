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
CREATE INDEX IF NOT EXISTS previews_by_attempt ON previews(session_id,attempt_id);
CREATE INDEX IF NOT EXISTS events_by_attempt ON events(session_id,attempt_id);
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

-- An explicit same-project starting point. No code or active preview is copied
-- until the separate, authorized file build. The original session never moves.
CREATE TABLE IF NOT EXISTS session_source_starts (
    session_id TEXT PRIMARY KEY NOT NULL REFERENCES project_sessions(session_id),
    preview_id TEXT NOT NULL REFERENCES previews(id),
    binding TEXT NOT NULL CHECK(json_valid(binding)),
    file TEXT NOT NULL CHECK(json_valid(file))
);
CREATE TRIGGER IF NOT EXISTS freeze_session_source_start BEFORE UPDATE ON session_source_starts
BEGIN SELECT RAISE(ABORT,'Session source is immutable'); END;
CREATE TRIGGER IF NOT EXISTS keep_session_source_start BEFORE DELETE ON session_source_starts
BEGIN SELECT RAISE(ABORT,'Session source is permanent'); END;

-- Single-owner settings. No context rows are created for new or existing projects.
CREATE TABLE IF NOT EXISTS project_model_context (
    project_id TEXT PRIMARY KEY NOT NULL REFERENCES projects(project_id),
    note TEXT NOT NULL CHECK (length(note) <= 600),
    use_preferences INTEGER NOT NULL CHECK (use_preferences IN (0,1))
);
CREATE TABLE IF NOT EXISTS modeling_preferences (
    id INTEGER PRIMARY KEY CHECK (id=1),
    preferences TEXT NOT NULL CHECK (length(preferences) BETWEEN 1 AND 300)
);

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

-- Host-only references. A provider generation is random and contains no configuration.
CREATE TABLE IF NOT EXISTS model_turns (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(id),
    generation TEXT NOT NULL,
    previous TEXT REFERENCES model_turns(attempt_id),
    reply_event_id INTEGER UNIQUE REFERENCES events(id)
);

-- Only a current ask may be resumed. No endpoint, key or source window contents.
CREATE TABLE IF NOT EXISTS model_questions (
    session_id TEXT PRIMARY KEY REFERENCES sessions(id),
    attempt_id TEXT NOT NULL UNIQUE REFERENCES model_turns(attempt_id),
    destination TEXT NOT NULL,
    generation TEXT NOT NULL,
    resume TEXT NOT NULL
);

-- A submitted answer occupies the ask until it produces a result. A failed
-- answer may be replaced only after consent for this exact session cursor.
CREATE TABLE IF NOT EXISTS model_question_claims (
    question_id TEXT PRIMARY KEY REFERENCES model_questions(attempt_id) ON DELETE CASCADE,
    answer_id TEXT NOT NULL UNIQUE REFERENCES model_turns(attempt_id),
    head_preview_id TEXT REFERENCES previews(id),
    authorized INTEGER NOT NULL DEFAULT 0 CHECK(authorized IN (0,1))
);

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

-- Only STEP imports are admitted. Other kinds can occur in migrated journals;
-- their immutable history and ownership are retained, never re-dispatched.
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
    kind TEXT NOT NULL CHECK(length(kind)>0),
    state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN ('queued','claimed','settled')),
    worker_id TEXT,
    step_sha256 TEXT,
    step_size INTEGER,
    step_bytes BLOB,
    cancelled INTEGER NOT NULL DEFAULT 0 CHECK(cancelled IN (0,1)),
    CHECK((kind<>'frozen_step' AND step_sha256 IS NULL AND step_size IS NULL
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
