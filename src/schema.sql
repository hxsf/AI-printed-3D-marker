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
PRAGMA user_version=1;
