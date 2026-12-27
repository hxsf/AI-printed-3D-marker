use crate::contract::*;
use crate::project_dialogue::ProjectDialogue;
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde_json::{Value, json};
use std::{io::Cursor, path::PathBuf, sync::Mutex};
use uuid::Uuid;

pub struct Store {
    connection: Mutex<Connection>,
    event_wake: tokio::sync::watch::Sender<Option<i64>>,
    pub(crate) model_streams: crate::provider::live::Streams,
    root: PathBuf,
    pub(crate) managed_writers: crate::projects::ManagedWriters,
}

enum AttemptOrigin<'a> {
    StagedStep,
    FcstdSelection,
    Resume {
        previous: &'a str,
        checkpoint: &'a Value,
        submission_id: Option<&'a str>,
    },
    Correction {
        previous: &'a str,
    },
}

pub(crate) struct CadSnapshot {
    pub identity: Value,
    pub files: Vec<(String, Vec<u8>)>,
}

#[derive(Debug)]
pub struct Error {
    pub status: u16,
    pub code: &'static str,
    pub message: String,
    pub(crate) active_session_id: Option<String>,
}

pub type Result<T> = std::result::Result<T, Error>;

impl Error {
    pub(crate) fn new(status: u16, code: &'static str, message: impl Into<String>) -> Self {
        Self {
            status,
            code,
            message: message.into(),
            active_session_id: None,
        }
    }
    pub fn internal(message: impl Into<String>) -> Self {
        // Log diagnostic details locally; do not expose filesystem or SQL details over HTTP.
        eprintln!("API error: {}", message.into());
        Self::new(500, "internal_error", "Internal storage error")
    }
    pub(crate) fn missing() -> Self {
        Self::new(404, "not_found", "Resource not found")
    }
    pub(crate) fn invalid(message: impl Into<String>) -> Self {
        Self::new(422, "bad_input", message)
    }
    pub(crate) fn reference(message: impl Into<String>) -> Self {
        Self::new(422, "invalid_reference", message)
    }
}

impl From<rusqlite::Error> for Error {
    fn from(value: rusqlite::Error) -> Self {
        Self::internal(value.to_string())
    }
}
impl From<std::io::Error> for Error {
    fn from(value: std::io::Error) -> Self {
        Self::internal(value.to_string())
    }
}
impl From<serde_json::Error> for Error {
    fn from(value: serde_json::Error) -> Self {
        Self::internal(value.to_string())
    }
}

fn id() -> String {
    Uuid::new_v4().to_string()
}
pub(crate) fn text(value: &str, name: &str, max: usize) -> Result<()> {
    if value.trim().is_empty() || value.len() > max {
        return Err(Error::invalid(format!(
            "{name} must contain 1..={max} bytes of nonblank text"
        )));
    }
    Ok(())
}
pub(crate) fn parse(value: String) -> rusqlite::Result<Value> {
    serde_json::from_str(&value).map_err(|e| {
        rusqlite::Error::FromSqlConversionFailure(0, rusqlite::types::Type::Text, Box::new(e))
    })
}

impl Store {
    pub(crate) fn root(&self) -> &std::path::Path {
        &self.root
    }

    pub fn open(root: PathBuf) -> Result<Self> {
        Self::open_with_feedback_budget(root, None)
    }

    /// Administrator-only startup setting; None keeps the stored data-directory limit.
    pub fn open_with_feedback_budget(root: PathBuf, feedback_limit: Option<u64>) -> Result<Self> {
        std::fs::create_dir_all(&root)?;
        let root = root.canonicalize()?;
        let mut connection = Connection::open(root.join("state.sqlite3"))?;
        connection.busy_timeout(std::time::Duration::from_secs(5))?;
        connection.execute_batch(
            "PRAGMA foreign_keys=ON; PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;",
        )?;
        let tx = connection.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let version: i64 = tx.query_row("PRAGMA user_version", [], |r| r.get(0))?;
        // v15 belongs to a separate worker schema, which this branch cannot open.
        if version > 14 && !matches!(version, 16..=23) {
            return Err(Error::internal("Unsupported database schema for this API"));
        }
        if version < 13 {
            // Replace only the three draft DELETE guards atomically with v13 DDL.
            // Captures without the new frozen opt-in policy remain immutable.
            tx.execute_batch(
                "DROP TRIGGER IF EXISTS immutable_feedback_capture_delete;
                 DROP TRIGGER IF EXISTS immutable_feedback_capture_file_delete;
                 DROP TRIGGER IF EXISTS immutable_feedback_image_delete;",
            )?;
        }
        // Both v6 branches used the same version for different tables. Run all additive DDL.
        // Preserve old receipts, claim ownership and FIFO while adding STEP fields.
        let upgrade_jobs = version < 23 && tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='remote_worker_jobs')",
            [], |r| r.get::<_,bool>(0),
        )?;
        // SQLite retargets child FKs on a table rename. Keep the existing
        // reservation journals and confirmation receipts with their jobs.
        let mut dependents = Vec::new();
        if upgrade_jobs {
            for table in ["remote_worker_reservations", "parameter_confirmations"] {
                if tx.query_row(
                    "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?1)",
                    [table],
                    |r| r.get::<_, bool>(0),
                )? {
                    if table == "parameter_confirmations" {
                        tx.execute_batch("DROP TRIGGER IF EXISTS immutable_parameter_confirmation_update;
                                          DROP TRIGGER IF EXISTS immutable_parameter_confirmation_delete;")?;
                    }
                    tx.execute_batch(&format!("ALTER TABLE {table} RENAME TO previous_{table};"))?;
                    dependents.push(table);
                }
            }
            tx.execute_batch(
                "DROP INDEX IF EXISTS one_claimed_remote_worker_job;
                ALTER TABLE remote_worker_jobs RENAME TO previous_worker_jobs;",
            )?;
        }
        let schema = include_str!("schema.sql");
        if version == 18 {
            crate::message_files::migrate_v18(&tx, schema)?;
        } else {
            tx.execute_batch(schema)?;
        }
        if version < 20 {
            // Keep the v18 -> v19 schema comparison exact. Existing receipts stay unnamed.
            tx.execute_batch(
                "ALTER TABLE conversation_files ADD COLUMN display_name TEXT
                    CHECK(display_name IS NULL OR (typeof(display_name)='text'
                        AND length(CAST(display_name AS BLOB)) BETWEEN 1 AND 255));
                 CREATE TRIGGER freeze_conversation_file_name BEFORE UPDATE OF display_name ON conversation_files
                 WHEN NEW.display_name IS NOT OLD.display_name
                 BEGIN SELECT RAISE(ABORT,'Conversation file name is immutable'); END;",
            )?;
        }
        if upgrade_jobs {
            let columns = if version < 17 {
                "rowid,attempt_id,kind,state,worker_id"
            } else {
                "rowid,attempt_id,kind,state,worker_id,step_sha256,step_size,step_bytes,cancelled"
            };
            tx.execute_batch(&format!(
                "INSERT INTO remote_worker_jobs({columns})
                 SELECT {columns} FROM previous_worker_jobs;"
            ))?;
            if dependents.contains(&"parameter_confirmations") {
                // Relink immutable historical receipts. New stores have no proposal tables.
                tx.execute_batch("CREATE TABLE IF NOT EXISTS parameter_confirmations (
    proposal_id TEXT NOT NULL PRIMARY KEY REFERENCES parameter_proposals(proposal_id),
    submission_id TEXT NOT NULL UNIQUE,
    attempt_id TEXT NOT NULL UNIQUE REFERENCES remote_worker_jobs(attempt_id)
);
CREATE TRIGGER IF NOT EXISTS immutable_parameter_confirmation_update BEFORE UPDATE ON parameter_confirmations
BEGIN SELECT RAISE(ABORT,'Parameter confirmations are immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_parameter_confirmation_delete BEFORE DELETE ON parameter_confirmations
BEGIN SELECT RAISE(ABORT,'Parameter confirmations are immutable'); END;")?;
            }
            for table in dependents {
                tx.execute_batch(&format!(
                    "INSERT INTO {table} SELECT * FROM previous_{table};
                                          DROP TABLE previous_{table};"
                ))?;
            }
            tx.execute_batch("DROP TABLE previous_worker_jobs;")?;
        }
        tx.pragma_update(None, "user_version", 23)?;
        crate::feedback_budget::init(&tx, feedback_limit, version < 12)?;
        tx.commit()?;
        // Only wake subscribers here. The connection mutex serializes their
        // cursor reads after this transaction commits or rolls back. A hook
        // notification alone can never expose an uncommitted event.
        let (event_wake, _) = tokio::sync::watch::channel(Some(0));
        let wake = event_wake.clone();
        connection.update_hook(Some(move |action, db: &str, table: &str, row_id| {
            if action == rusqlite::hooks::Action::SQLITE_INSERT && db == "main" && table == "events"
            {
                wake.send_if_modified(|last| {
                    if last.is_none() {
                        return false;
                    }
                    *last = Some(row_id);
                    true
                });
            }
        }));
        Ok(Self {
            connection: Mutex::new(connection),
            event_wake,
            model_streams: Default::default(),
            managed_writers: Default::default(),
            root,
        })
    }

    pub(crate) fn connection(&self) -> Result<std::sync::MutexGuard<'_, Connection>> {
        self.connection
            .lock()
            .map_err(|_| Error::internal("Database lock poisoned"))
    }

    pub fn create_session(&self) -> Result<Value> {
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let sid = insert_session(&tx)?;
        let result = session(&tx, &sid)?;
        tx.commit()?;
        Ok(result)
    }

    pub fn session(&self, sid: &str) -> Result<Value> {
        session(&*self.connection()?, sid)
    }
    pub fn attempt(&self, aid: &str) -> Result<Value> {
        attempt(&*self.connection()?, aid)
    }

    pub fn start_attempt(&self, sid: &str, input: StartAttempt) -> Result<Value> {
        text(&input.goal, "goal", 32_768)?;
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let result = self.start_attempt_in(&tx, sid, input, false)?;
        tx.commit()?;
        Ok(result)
    }

    pub(crate) fn start_attempt_in(
        &self,
        tx: &Connection,
        sid: &str,
        input: StartAttempt,
        from_message: bool,
    ) -> Result<Value> {
        // /messages validates the user text before serializing it with
        // frozen locators. JSON escaping alone can take six bytes per byte.
        let envelope = if from_message { 256 * 1024 } else { 32 * 1024 };
        text(&input.goal, "goal", envelope)?;
        if ProjectDialogue::reserved(&input.goal) {
            return Err(Error::invalid(
                "Initial dialogue starts from a saved user message",
            ));
        }
        let current = session(tx, sid)?;
        if current["input_revision"].as_i64() != Some(input.expected_input_revision) {
            return Err(Error::new(
                409,
                "revision_conflict",
                "Read the session again before starting another attempt",
            ));
        }
        if let Some(base) = &input.base_preview_id {
            let belongs = tx
                .query_row("SELECT session_id FROM previews WHERE id=?1", [base], |r| {
                    r.get::<_, String>(0)
                })
                .optional()?;
            if belongs.as_deref() != Some(sid) {
                return Err(Error::reference(
                    "base_preview_id must belong to this session",
                ));
            }
        }
        if let Some(goal) = crate::source_edit::SourceGoal::read(&input.goal) {
            goal.validate()?;
            if goal.target_pick.is_some()
                || goal.model_intent.is_some()
                || (goal.message.is_some() && !from_message)
            {
                return Err(Error::invalid(
                    "Message-bound source attempts must use /messages",
                ));
            }
            let base = input
                .base_preview_id
                .as_deref()
                .ok_or_else(Error::missing)?;
            if current["state"] != "idle" {
                return Err(Error::new(409, "agent_busy", "Wait for the active attempt"));
            }
            if crate::source_git::source_commit(tx, base)?.as_deref()
                != Some(&goal.source_commit_id)
            {
                return Err(Error::reference(
                    "Source commit does not bind the selected preview",
                ));
            }
            if let Some(parameter) = &goal.parameter {
                crate::parameters::verify_source_goal(self.root(), tx, base, &goal, parameter)?;
            }
        }
        let origin = if input.goal == crate::fcstd::GOAL {
            if !from_message || input.base_preview_id.is_none() || current["state"] != "idle" {
                return Err(Error::invalid(
                    "An FCStd request needs a new, bound conversation message",
                ));
            }
            Some(AttemptOrigin::FcstdSelection)
        } else {
            None
        };
        self.replace_attempt(tx, sid, input, origin)
    }

    pub(crate) fn editable_parameters(&self, preview: &str) -> Result<Value> {
        crate::parameters::declaration(self.root(), &*self.connection()?, preview)
    }

    #[cfg(test)]
    fn parameter_edit_goal(&self, sid: &str, input: StartParameterEdit) -> Result<StartAttempt> {
        let conn = self.connection()?;
        self.parameter_edit_goal_in(&conn, sid, input)
    }

    pub(crate) fn parameter_edit_goal_in(
        &self,
        conn: &Connection,
        sid: &str,
        input: StartParameterEdit,
    ) -> Result<StartAttempt> {
        let session = session(conn, sid)?;
        if session["input_revision"].as_i64() != Some(input.expected_input_revision) {
            return Err(Error::new(
                409,
                "revision_conflict",
                "Read the session again before editing parameters",
            ));
        }
        if session["state"] != "idle" {
            return Err(Error::new(
                409,
                "agent_busy",
                "Wait for the active attempt or use its correction command",
            ));
        }
        let owns_base = conn.query_row(
            "SELECT EXISTS(SELECT 1 FROM previews WHERE id=?1 AND session_id=?2)",
            params![input.base_preview_id, sid],
            |row| row.get::<_, bool>(0),
        )?;
        if !owns_base {
            return Err(Error::reference(
                "The base preview must belong to the session",
            ));
        }
        crate::parameters::attempt(
            self.root(),
            conn,
            input.expected_input_revision,
            &input.base_preview_id,
            input.parameter,
        )
    }

    #[cfg(test)]
    fn correct_parameter_edit(&self, aid: &str, input: CorrectParameterEdit) -> Result<Value> {
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let previous = fence(&tx, aid, input.input_revision, true)?;
        let result = self.correct_parameter_edit_in(&tx, &previous, input)?;
        tx.commit()?;
        Ok(result)
    }

    pub(crate) fn correct_parameter_edit_in(
        &self,
        tx: &Connection,
        previous: &Value,
        input: CorrectParameterEdit,
    ) -> Result<Value> {
        let target = crate::parameters::target(previous["goal"].as_str().unwrap())
            .ok_or_else(|| Error::invalid("Only a manual parameter attempt can be revised here"))?;
        let base = previous["base_preview_id"]
            .as_str()
            .ok_or_else(|| Error::reference("A declared base preview is required"))?;
        let replacement = crate::parameters::attempt(
            self.root(),
            tx,
            input.input_revision,
            base,
            input.parameter,
        )?;
        if crate::parameters::target(&replacement.goal) == Some(target) {
            return Err(Error::new(
                422,
                "parameter_unchanged",
                "The value is already being built",
            ));
        }
        let sid = previous["session_id"].as_str().unwrap();
        self.replace_attempt(
            tx,
            sid,
            replacement,
            Some(AttemptOrigin::Correction {
                previous: previous["id"].as_str().unwrap(),
            }),
        )
    }

    pub fn resume_attempt(&self, aid: &str, input: ResumeAttempt) -> Result<Value> {
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let previous = fence(&tx, aid, input.input_revision, true)?;
        if previous["checkpoint"].is_null()
            && ProjectDialogue::read(previous["goal"].as_str().unwrap()).is_none()
        {
            return Err(Error::new(
                409,
                "no_checkpoint",
                "Attempt has no saved checkpoint",
            ));
        }
        let sid = previous["session_id"].as_str().unwrap();
        let next = StartAttempt {
            expected_input_revision: input.input_revision,
            base_preview_id: previous["base_preview_id"].as_str().map(str::to_owned),
            goal: previous["goal"].as_str().unwrap().to_owned(),
        };
        let result = self.replace_attempt(
            &tx,
            sid,
            next,
            Some(AttemptOrigin::Resume {
                previous: aid,
                checkpoint: &previous["checkpoint"],
                submission_id: previous["submission_id"].as_str(),
            }),
        )?;
        tx.commit()?;
        Ok(result)
    }

    pub(crate) fn enqueue_initial_message(
        &self,
        tx: &Connection,
        sid: &str,
        message_id: i64,
        reply_to: Option<&str>,
    ) -> Result<Option<Value>> {
        let current = session(tx, sid)?;
        if !current["current_preview_id"].is_null() {
            return Ok(None);
        }
        let mut clarification_of = None;
        let mut correction_of = None;
        if let Some(id) = current["current_attempt_id"].as_str() {
            let prior = attempt(tx, id)?;
            if let Some(goal) = ProjectDialogue::read(prior["goal"].as_str().unwrap()) {
                let need = pending_clarification(&prior);
                if need == Some(ClarificationNeed::SourceQuestion)
                    || (reply_to.is_some()
                        && current["recoverable_question_id"].as_str() == reply_to)
                {
                    // Managed ask is explicit. “Send separately” must start with no old context.
                    clarification_of = reply_to.map(str::to_owned);
                } else if prior["state"] == "running" {
                    correction_of = Some(id);
                    clarification_of = goal.clarification_of;
                }
            } else if current["state"] == "running" || pending_clarification(&prior).is_some() {
                return Ok(None);
            }
        }
        let input = StartAttempt {
            expected_input_revision: current["input_revision"].as_i64().unwrap(),
            base_preview_id: None,
            goal: serde_json::to_string(&ProjectDialogue::new(message_id, clarification_of))?,
        };
        self.replace_attempt(
            tx,
            sid,
            input,
            correction_of.map(|previous| AttemptOrigin::Correction { previous }),
        )
        .map(Some)
    }

    fn replace_attempt(
        &self,
        tx: &Connection,
        sid: &str,
        input: StartAttempt,
        origin: Option<AttemptOrigin<'_>>,
    ) -> Result<Value> {
        // All starts, including Worker jobs and message-driven builds, pass here
        // inside the same immediate transaction, before allocation or supersession.
        let staged = matches!(origin, Some(AttemptOrigin::StagedStep));
        let fcstd_selection = matches!(origin, Some(AttemptOrigin::FcstdSelection));
        if fcstd_selection {
            crate::projects::admit_attempt(self, tx, sid, false, true)?;
        } else {
            crate::projects::admit_writer(self, tx, sid, origin.is_some() && !staged)?;
        }
        let revision = input
            .expected_input_revision
            .checked_add(1)
            .ok_or_else(|| Error::invalid("Input revision exhausted"))?;
        let aid = id();
        let workspace = self.root.join("workspaces").join(sid).join(&aid);
        // STEP conversion uses isolated producer scratch, never an API workspace.
        if !staged {
            std::fs::create_dir_all(&workspace)?;
        }
        tx.execute(
            "UPDATE attempts SET state='superseded' WHERE session_id=?1 AND state='running'",
            [sid],
        )?;
        let checkpoint = match &origin {
            Some(AttemptOrigin::Resume { checkpoint, .. }) => Some(checkpoint.to_string()),
            _ => None,
        };
        tx.execute("INSERT INTO attempts(id,session_id,input_revision,base_preview_id,goal,workspace_path,checkpoint) VALUES (?1,?2,?3,?4,?5,?6,?7)",
            params![aid,sid,revision,input.base_preview_id,input.goal,workspace.to_string_lossy(),checkpoint])?;
        tx.execute("UPDATE sessions SET current_attempt_id=?1,input_revision=?2,state='running' WHERE id=?3", params![aid,revision,sid])?;
        let (kind, mut payload) = match origin {
            Some(AttemptOrigin::Resume {
                previous,
                submission_id,
                ..
            }) => {
                let mut payload = json!({
                    "input_revision": revision, "previous_attempt_id": previous,
                });
                if let Some(id) = submission_id {
                    payload["submission_id"] = json!(id);
                }
                ("attempt_resumed", payload)
            }
            Some(AttemptOrigin::Correction { previous }) => (
                "attempt_corrected",
                json!({"input_revision": revision, "previous_attempt_id": previous}),
            ),
            None | Some(AttemptOrigin::StagedStep | AttemptOrigin::FcstdSelection) => {
                ("attempt_started", json!({"input_revision":revision}))
            }
        };
        if let Some(dialogue) = ProjectDialogue::read(&input.goal) {
            payload["message_id"] = json!(dialogue.message_id);
            payload["clarification_of"] = json!(dialogue.clarification_of);
        }
        let accepted = event(tx, sid, &aid, None, kind, payload)?;
        let mut result = attempt(tx, &aid)?;
        if matches!(kind, "attempt_started" | "attempt_corrected")
            && crate::source_edit::SourceGoal::read(&input.goal).is_some()
        {
            result["acceptance_event"] = accepted;
        }
        Ok(result)
    }

    pub fn checkpoint(&self, aid: &str, input: Checkpoint) -> Result<Value> {
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        crate::step_import::reject_generic(&tx, aid)?;
        let a = fence(&tx, aid, input.input_revision, true)?;
        if crate::source_edit::is_source_goal(a["goal"].as_str().unwrap())
            || a["goal"] == crate::fcstd::GOAL
            || input.checkpoint["schema"] == CLARIFICATION_SCHEMA
        {
            return Err(Error::invalid("Only the API can checkpoint managed turns"));
        }
        let payload = json!({"input_revision": input.input_revision});
        tx.execute(
            "UPDATE attempts SET checkpoint=?1 WHERE id=?2",
            params![input.checkpoint.to_string(), aid],
        )?;
        event(
            &tx,
            a["session_id"].as_str().unwrap(),
            aid,
            None,
            "checkpoint",
            payload,
        )?;
        let result = attempt(&tx, aid)?;
        tx.commit()?;
        Ok(result)
    }

    pub fn finish(&self, aid: &str, input: FinishAttempt) -> Result<Value> {
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        crate::step_import::reject_generic(&tx, aid)?;
        let a = fence(&tx, aid, input.input_revision, true)?;
        if matches!(input.outcome, Outcome::Completed)
            && crate::source_edit::is_source_goal(a["goal"].as_str().unwrap())
        {
            return Err(Error::invalid(
                "Source edits complete by archiving their build",
            ));
        }
        let state = match input.outcome {
            Outcome::Completed => "completed",
            Outcome::Failed => "failed",
        };
        finish_attempt(&tx, aid, a["session_id"].as_str().unwrap(), state)?;
        let result = attempt(&tx, aid)?;
        tx.commit()?;
        Ok(result)
    }

    pub fn add_preview(&self, aid: &str, input: PreviewInput) -> Result<Value> {
        self.archive_preview(aid, input, false)
    }

    pub(crate) fn archive_preview(
        &self,
        aid: &str,
        input: PreviewInput,
        source_build: bool,
    ) -> Result<Value> {
        let snapshot = crate::snapshot::validate(input.snapshot)?;
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        crate::step_import::reject_generic(&tx, aid)?;
        let result = self.archive_validated(
            &tx,
            aid,
            input.input_revision,
            input.complete,
            source_build,
            &snapshot,
        )?;
        tx.commit()?;
        Ok(result)
    }

    pub(crate) fn start_step_in(&self, tx: &Connection, sid: &str) -> Result<String> {
        if session(tx, sid)?["input_revision"] != 0 {
            return Err(Error::invalid("STEP requires a new empty session"));
        }
        let row = self.replace_attempt(
            tx,
            sid,
            StartAttempt {
                expected_input_revision: 0,
                base_preview_id: None,
                goal: "导入只读 STEP 几何".into(),
            },
            Some(AttemptOrigin::StagedStep),
        )?;
        Ok(row["id"].as_str().unwrap().to_owned())
    }

    pub(crate) fn archive_step_in(
        &self,
        tx: &Connection,
        aid: &str,
        snapshot: &crate::snapshot::ValidatedSnapshot,
    ) -> Result<()> {
        if snapshot.manifest["source"]["kind"] != "frozen_step" {
            return Err(Error::invalid("Expected a frozen STEP origin"));
        }
        self.archive_validated(tx, aid, 1, true, false, snapshot)?;
        Ok(())
    }

    pub(crate) fn archive_fcstd(
        &self,
        aid: &str,
        input: crate::contract::SnapshotInput,
    ) -> Result<Value> {
        let mut conn = self.connection()?;
        let data = crate::message_files::frozen_fcstd(&conn, aid)?;
        let revision = attempt(&conn, aid)?["input_revision"]
            .as_i64()
            .ok_or_else(Error::missing)?;
        let snapshot = crate::snapshot::validate_fcstd(input, &data)?;
        let tx = conn.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        let a = fence(&tx, aid, revision, true)?;
        if a["model_uid"] != snapshot.identity["model_uid"] || !a["base_preview_id"].is_null() {
            return Err(Error::reference(
                "The FCStd does not belong to this empty session",
            ));
        }
        let result = self.archive_validated(&tx, aid, revision, true, false, &snapshot)?;
        tx.commit()?;
        Ok(result)
    }

    // The model can observe a draft only after the same geometry, parent and
    // selection checks as a public preview. The final write repeats the fence.
    pub(crate) fn check_snapshot(
        &self,
        tx: &Connection,
        aid: &str,
        revision: i64,
        source_build: bool,
        snapshot: &crate::snapshot::ValidatedSnapshot,
    ) -> Result<(Value, Option<Value>)> {
        let manifest = snapshot
            .artifacts
            .iter()
            .find(|a| a.name == "manifest.json")
            .ok_or_else(|| Error::internal("Validated snapshot omitted manifest"))?;
        // Main snapshot decoding and validation run before the transaction.
        // Eligibility, CAD/base association and parameter-diff metadata bindings
        // are checked under the same write fence as the archive commit.
        let a = fence(tx, aid, revision, true)?;
        if a["goal"] == crate::fcstd::GOAL && snapshot.manifest["source"]["kind"] != "frozen_fcstd"
        {
            return Err(Error::invalid(
                "Box copies require the isolated document runner",
            ));
        }
        if crate::source_edit::is_source_goal(a["goal"].as_str().unwrap()) != source_build {
            return Err(Error::invalid(
                "Source snapshots must come from the isolated build runner",
            ));
        }
        if let Some(root) = crate::source_project::ManagedRoot::for_attempt(&a) {
            root.verify_result(&a["model_uid"], snapshot)?;
        }
        let sid = a["session_id"].as_str().unwrap();
        validate_cad_base(
            tx,
            sid,
            a["base_preview_id"].as_str(),
            snapshot,
            &manifest.sha256,
        )?;
        let native = crate::source_project::NATIVE_VERSION;
        let mut part = None;
        let mut source_edit = None;
        if let Some(goal) = crate::source_edit::SourceGoal::read(a["goal"].as_str().unwrap())
            && (goal.parameter.is_some() || crate::provider::source::authorized(tx, aid, &a))
        {
            let base = a["base_preview_id"].as_str().ok_or_else(Error::missing)?;
            let before: Value = tx.query_row(
                "SELECT cad_identity FROM preview_snapshots WHERE preview_id=?1",
                [base],
                |row| parse(row.get(0)?),
            )?;
            // A source patch must not silently downgrade a native project to
            // mesh/STEP output or change a CadQuery project into a native one.
            if (before["version"] == native) != (snapshot.identity["version"] == native) {
                return Err(Error::invalid(
                    "Source edit changed the selected FreeCAD engine",
                ));
            }
            if before["version"] == native {
                // Resolve the frozen mark again under the archive write fence.
                part = crate::source_edit::ParameterDiffBase::managed(tx, aid, base, &before)?
                    .selected_part;
            }
            let report = crate::parameter_diff::validate_target(
                snapshot,
                &before,
                part.as_ref().map(|p| &p.edit),
            )?;
            if before["version"] == native {
                let changes = report["changes"].as_array().ok_or_else(Error::missing)?;
                let target = match &part {
                    None => before["part_id"].as_str(),
                    Some(p) if p.edit.add.is_empty() && p.edit.parts.len() == 1 => {
                        Some(p.edit.parts[0].as_str())
                    }
                    _ => None,
                };
                let total = |side: &str| {
                    changes
                        .iter()
                        .filter_map(|c| c["regions"][side]["volume_mm3"].as_f64())
                        .reduce(|a, b| a + b)
                };
                let mut summary = json!({
                    "base_preview_id":base,
                    "target_part":target,
                    "target_pick":goal.target_pick,
                    "model_intent":goal.model_intent,
                    "added_mm3":total("added"),"removed_mm3":total("removed"),
                });
                if target.is_none() {
                    summary["part_changes"] = Value::Array(
                        changes
                            .iter()
                            .map(|c| {
                                json!({
                                    "part_id":c["part_id"],"type":c["type"],
                                    "added_mm3":c["regions"]["added"]["volume_mm3"],
                                    "removed_mm3":c["regions"]["removed"]["volume_mm3"],
                                })
                            })
                            .collect(),
                    );
                }
                source_edit = Some(summary);
            }
        }
        if source_build && snapshot.identity["version"] == native {
            crate::source_project::verify_native(snapshot, part.as_ref())?;
        }
        Ok((a, source_edit))
    }

    pub(crate) fn archive_validated(
        &self,
        tx: &Connection,
        aid: &str,
        revision: i64,
        complete: bool,
        source_build: bool,
        snapshot: &crate::snapshot::ValidatedSnapshot,
    ) -> Result<Value> {
        let model = snapshot
            .artifacts
            .iter()
            .find(|a| a.name == "model.stl")
            .ok_or_else(|| Error::internal("Validated snapshot omitted STL"))?;
        let manifest = snapshot
            .artifacts
            .iter()
            .find(|a| a.name == "manifest.json")
            .ok_or_else(|| Error::internal("Validated snapshot omitted manifest"))?;
        let (a, source_edit) = self.check_snapshot(tx, aid, revision, source_build, snapshot)?;
        let sid = a["session_id"].as_str().ok_or_else(Error::missing)?;
        let pid = id();
        tx.execute("INSERT INTO previews(id,session_id,attempt_id,input_revision,base_preview_id,source_python,parameters,geometry_refs,stl,sha256) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10)",
            params![pid,sid,aid,revision,a["base_preview_id"].as_str(),snapshot.source_python,snapshot.parameters.to_string(),serde_json::to_string(&snapshot.geometry_refs)?,model.bytes,model.sha256])?;
        tx.execute("INSERT INTO preview_snapshots(preview_id,cad_identity,manifest_sha256) VALUES (?1,?2,?3)",
            params![pid,snapshot.identity.to_string(),manifest.sha256])?;
        for artifact in &snapshot.artifacts {
            // Keep STL in the original immutable previews column so a v1 row stays
            // readable without copying or rewriting its historical bytes.
            if artifact.name != "model.stl" {
                tx.execute("INSERT INTO snapshot_artifacts(preview_id,name,content,sha256,media_type) VALUES (?1,?2,?3,?4,?5)",
                    params![pid,artifact.name,artifact.bytes,artifact.sha256,artifact.media_type])?;
            }
        }
        tx.execute(
            "UPDATE sessions SET current_preview_id=?1 WHERE id=?2",
            params![pid, sid],
        )?;
        let mut payload = json!({"preview_id":pid});
        if let Some(edit) = source_edit {
            payload["source_edit"] = edit;
        }
        event(tx, sid, aid, Some(&pid), "preview", payload)?;
        if complete {
            finish_attempt(tx, aid, sid, "completed")?;
        }
        // Geometry-only origins have no editable source or synthetic Git history.
        if !matches!(
            snapshot.manifest["source"]["kind"].as_str(),
            Some("frozen_step" | "frozen_fcstd")
        ) {
            // The attempt is fenced for the entire operation. Git objects are pinned
            // before SQLite makes the preview, its event and any completion visible.
            let commit = crate::source_git::archive(self.root(), tx, &pid)?;
            tx.execute(
                "INSERT INTO preview_source_commits(preview_id,commit_id) VALUES (?1,?2)",
                params![pid, commit],
            )?;
        }
        preview(tx, &pid)
    }

    pub fn preview(&self, pid: &str) -> Result<Value> {
        preview(&*self.connection()?, pid)
    }

    pub fn previews(&self, sid: &str) -> Result<Vec<Value>> {
        let conn = self.connection()?;
        session(&conn, sid)?;
        preview_rows(&conn, "p.session_id=?1", [sid], true)
    }

    pub fn model(&self, pid: &str) -> Result<(Vec<u8>, String)> {
        self.connection()?
            .query_row("SELECT stl,sha256 FROM previews WHERE id=?1", [pid], |r| {
                Ok((r.get(0)?, r.get(1)?))
            })
            .optional()?
            .ok_or_else(Error::missing)
    }

    pub fn artifact(&self, pid: &str, name: &str) -> Result<(Vec<u8>, String, String)> {
        if name == "model.stl" {
            let (bytes, digest) = self.model(pid)?;
            return Ok((bytes, digest, "model/stl".to_owned()));
        }
        self.connection()?.query_row(
            "SELECT content,sha256,media_type FROM snapshot_artifacts WHERE preview_id=?1 AND name=?2",
            params![pid,name], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))
            .optional()?.ok_or_else(Error::missing)
    }

    pub(crate) fn cad_snapshot(&self, pid: &str) -> Result<CadSnapshot> {
        let conn = self.connection()?;
        let Some((identity, _)) = snapshot_binding(&conn, pid)? else {
            let exists = conn.query_row(
                "SELECT EXISTS (SELECT 1 FROM previews WHERE id=?1)",
                [pid],
                |row| row.get::<_, bool>(0),
            )?;
            return Err(if exists {
                Error::new(
                    409,
                    "unbound_preview",
                    "Legacy preview has no verified CAD snapshot binding",
                )
            } else {
                Error::missing()
            });
        };
        // The CAD CLI verifies every manifest artifact. The archived source tree
        // is a separate namespace and is never staged as executable code.
        let mut stmt = conn.prepare(
            "SELECT name,content FROM snapshot_artifacts WHERE preview_id=?1 AND name NOT LIKE 'source/%'
             UNION ALL SELECT 'model.stl',stl FROM previews WHERE id=?1",
        )?;
        let files = stmt
            .query_map([pid], |row| Ok((row.get(0)?, row.get(1)?)))?
            .collect::<std::result::Result<Vec<_>, _>>()?;
        Ok(CadSnapshot { identity, files })
    }

    pub fn resolve_reference(&self, pid: &str, reference: GeometryReference) -> Result<Value> {
        let conn = self.connection()?;
        let p = preview(&conn, pid)?;
        if reference.preview_id != pid {
            return Err(Error::reference(
                "Reference must belong to the requested API preview",
            ));
        }
        if p["binding_status"] != "bound" {
            return Err(Error::new(
                409,
                "unbound_preview",
                "Legacy preview has no verified CAD snapshot binding",
            ));
        }
        let bytes: Vec<u8> = conn.query_row("SELECT content FROM snapshot_artifacts WHERE preview_id=?1 AND name='geometry-index.json'", [pid], |r| r.get(0))?;
        let index: Value = serde_json::from_slice(&bytes)?;
        let collection = match reference.kind {
            EntityKind::Face => "faces",
            EntityKind::Edge => "edges",
            EntityKind::Part => {
                return Err(Error::reference(
                    "Resolve requires a face or edge reference",
                ));
            }
        };
        let locator = index[collection]
            .as_array()
            .and_then(|items| {
                items.iter().find(|item| {
                    let r = &item["reference"];
                    match (r["part_id"].as_str(), r["element_id"].as_str()) {
                        (Some(part), Some(element)) => {
                            format!("{part}/{element}") == reference.entity_id
                        }
                        _ => false,
                    }
                })
            })
            .ok_or_else(|| {
                Error::reference("Geometry reference is not present in this snapshot")
            })?;
        Ok(
            json!({"api_reference":{"preview_id":pid,"kind":reference.kind,"entity_id":reference.entity_id},
            "cad_reference":locator["reference"],"locator":locator}),
        )
    }

    pub fn annotate(&self, pid: &str, input: AnnotationInput) -> Result<Value> {
        text(&input.text, "text", 32_768)?;
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let p = preview(&tx, pid)?;
        if input.reference.preview_id != pid {
            return Err(Error::reference(
                "reference.preview_id must equal the annotation's preview; references are never rebound",
            ));
        }
        let entity = Entity {
            kind: input.reference.kind,
            entity_id: input.reference.entity_id,
        };
        let entities: Vec<Entity> = serde_json::from_value(p["geometry_refs"].clone())?;
        if !entities.contains(&entity) {
            return Err(Error::reference(
                "Geometry reference is not present in this preview",
            ));
        }
        let annotation_id = id();
        let reference = json!({"preview_id":pid,"kind":entity.kind,"entity_id":entity.entity_id});
        tx.execute(
            "INSERT INTO annotations(id,preview_id,reference,text) VALUES (?1,?2,?3,?4)",
            params![annotation_id, pid, reference.to_string(), input.text],
        )?;
        let result =
            json!({"id":annotation_id,"preview_id":pid,"reference":reference,"text":input.text});
        tx.commit()?;
        Ok(result)
    }

    pub fn annotations(&self, pid: &str) -> Result<Vec<Value>> {
        let conn = self.connection()?;
        preview(&conn, pid)?;
        let mut stmt = conn.prepare(
            "SELECT id,reference,text FROM annotations WHERE preview_id=?1 ORDER BY rowid",
        )?;
        Ok(stmt.query_map([pid], |r| Ok(json!({"id":r.get::<_,String>(0)?,"preview_id":pid,"reference":parse(r.get(1)?)?,"text":r.get::<_,String>(2)?})))?
            .collect::<std::result::Result<Vec<_>,_>>()?)
    }

    pub fn append_event(&self, aid: &str, input: EventInput) -> Result<Value> {
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        crate::step_import::reject_generic(&tx, aid)?;
        let result = self.append_event_in(&tx, aid, input)?;
        tx.commit()?;
        Ok(result)
    }

    pub(crate) fn append_event_in(
        &self,
        tx: &Connection,
        aid: &str,
        input: EventInput,
    ) -> Result<Value> {
        text(&input.message, "message", 32_768)?;
        let a = fence(tx, aid, input.input_revision, input.clarification.is_some())?;
        let source_dialogue = crate::source_edit::SourceGoal::read(a["goal"].as_str().unwrap())
            .is_some_and(|goal| goal.text.is_some());
        if input.clarification.is_some() {
            return Err(Error::invalid("Only the managed ask tool can pause a turn"));
        }
        if matches!(
            input.source_tool,
            Some(crate::source_edit::SourceObservation::PatchSource { .. })
        ) {
            return Err(Error::invalid(
                "Patch success is recorded by the managed tool loop",
            ));
        }
        let valid_source_tool = match &input.source_tool {
            Some(crate::source_edit::SourceObservation::CreateSourceFile {
                path,
                sha256,
                byte_length,
            }) => crate::source_project::initial_files(&a).is_some_and(|files| {
                files.get(path).is_some_and(|text| {
                    *byte_length == text.len() && *sha256 == crate::snapshot::hash(text.as_bytes())
                })
            }),
            Some(_) => source_dialogue,
            None => true,
        };
        if input.source_tool.is_some() != matches!(input.stage, Some(ProgressStage::SourceTool))
            || !valid_source_tool
        {
            return Err(Error::invalid(
                "Source tool result does not match the accepted source workflow",
            ));
        }
        if let Some(timing) = &input.tool_timing {
            use crate::operation_trace::{ToolName, ToolStatus};
            timing.validate()?;
            let valid = match &input.source_tool {
                Some(observation) => {
                    matches!(timing.status, ToolStatus::Completed)
                        && timing.matches_observation(observation)
                }
                None => {
                    matches!(input.stage, Some(ProgressStage::CadBuild))
                        && matches!(timing.tool, ToolName::BuildSource)
                        && matches!(timing.status, ToolStatus::Started)
                        && (crate::source_edit::SourceGoal::read(a["goal"].as_str().unwrap())
                            .is_some()
                            || crate::source_project::initial_files(&a).is_some())
                }
            };
            if !valid || input.preview_id.is_some() {
                return Err(Error::invalid(
                    "Tool timing must match a completed source observation or a source build start",
                ));
            }
        }
        if let Some(pid) = &input.preview_id {
            let owner = tx
                .query_row("SELECT attempt_id FROM previews WHERE id=?1", [pid], |r| {
                    r.get::<_, String>(0)
                })
                .optional()?;
            if owner.as_deref() != Some(aid) {
                return Err(Error::reference(
                    "Supplement must refer to a preview from this attempt",
                ));
            }
        }
        let kind = if input.preview_id.is_some() {
            "supplement"
        } else {
            "progress"
        };
        let mut payload = json!({"message": input.message});
        if let Some(stage) = input.stage {
            if input.preview_id.is_some() || a["state"] != "running" {
                return Err(Error::invalid("A build stage requires a running attempt"));
            }
            if matches!(stage, ProgressStage::ModelReply) {
                return Err(Error::invalid("Only the API can record a model reply"));
            }
            if let Some(observation) = input.source_tool {
                payload["source_tool"] = json!(observation);
                payload["input_revision"] = json!(input.input_revision);
            }
            payload["stage"] = json!(stage);
        }
        if let Some(timing) = input.tool_timing {
            payload["tool_timing"] = json!(timing);
            payload["input_revision"] = json!(input.input_revision);
        }
        let result = event(
            tx,
            a["session_id"].as_str().unwrap(),
            aid,
            input.preview_id.as_deref(),
            kind,
            payload,
        )?;
        Ok(result)
    }

    pub(crate) fn subscribe_events(&self) -> tokio::sync::watch::Receiver<Option<i64>> {
        self.event_wake.subscribe()
    }

    /// Terminate long-lived response bodies before graceful HTTP shutdown.
    pub fn close_event_streams(&self) {
        self.event_wake.send_replace(None);
    }

    pub fn events(&self, sid: &str, after: i64) -> Result<Vec<Value>> {
        self.event_page(sid, after, 1000)
    }

    pub(crate) fn event_page(&self, sid: &str, after: i64, limit: usize) -> Result<Vec<Value>> {
        if after < 0 {
            return Err(Error::invalid("after must be nonnegative"));
        }
        let conn = self.connection()?;
        session(&conn, sid)?;
        events_after(&conn, sid, after, limit)
    }
}

pub(crate) fn event_row(row: &rusqlite::Row<'_>, sid: &str) -> rusqlite::Result<Value> {
    Ok(json!({"id":row.get::<_,i64>(0)?, "session_id":sid,
        "attempt_id":row.get::<_,String>(1)?, "preview_id":row.get::<_,Option<String>>(2)?,
        "kind":row.get::<_,String>(3)?, "payload":parse(row.get(4)?)?}))
}

pub(crate) fn events_after(
    conn: &Connection,
    sid: &str,
    after: i64,
    limit: usize,
) -> Result<Vec<Value>> {
    let mut stmt = conn.prepare("SELECT id,attempt_id,preview_id,kind,payload FROM events WHERE session_id=?1 AND id>?2 ORDER BY id LIMIT ?3")?;
    Ok(stmt
        .query_map(params![sid, after, limit], |row| event_row(row, sid))?
        .collect::<std::result::Result<Vec<_>, _>>()?)
}

pub(crate) fn insert_session(tx: &Connection) -> Result<String> {
    let sid = id();
    tx.execute(
        "INSERT INTO sessions(id,model_uid) VALUES (?1,?2)",
        params![sid, id()],
    )?;
    Ok(sid)
}

pub(crate) fn session(conn: &Connection, sid: &str) -> Result<Value> {
    let (mut session, failed) = conn.query_row("SELECT s.model_uid,s.input_revision,s.current_attempt_id,s.current_preview_id,s.state,a.checkpoint,a.state IS 'failed' FROM sessions s LEFT JOIN attempts a ON a.id=s.current_attempt_id WHERE s.id=?1", [sid], |r| {
        let checkpoint = r.get::<_,Option<String>>(5)?.map(parse).transpose()?;
        Ok((json!({"id":sid,"model_uid":r.get::<_,String>(0)?,"input_revision":r.get::<_,i64>(1)?,"current_attempt_id":r.get::<_,Option<String>>(2)?,"current_preview_id":r.get::<_,Option<String>>(3)?,"state":r.get::<_,String>(4)?,"checkpoint":checkpoint}), r.get::<_, bool>(6)?))
    }).optional()?.ok_or_else(Error::missing)?;
    if failed && let Some(question) = crate::provider::questions::recoverable(conn, sid)? {
        session["recoverable_question_id"] = json!(question);
    }
    Ok(session)
}

pub(crate) fn attempt(conn: &Connection, aid: &str) -> Result<Value> {
    let mut result = conn.query_row("SELECT a.session_id,s.model_uid,a.input_revision,a.base_preview_id,a.goal,a.workspace_path,a.state,a.checkpoint FROM attempts a JOIN sessions s ON s.id=a.session_id WHERE a.id=?1", [aid], |r| {
        let checkpoint = r.get::<_,Option<String>>(7)?.map(parse).transpose()?;
        Ok(json!({"id":aid,"session_id":r.get::<_,String>(0)?,"model_uid":r.get::<_,String>(1)?,"input_revision":r.get::<_,i64>(2)?,"base_preview_id":r.get::<_,Option<String>>(3)?,"goal":r.get::<_,String>(4)?,"workspace_path":r.get::<_,String>(5)?,"state":r.get::<_,String>(6)?,"checkpoint":checkpoint}))
    }).optional()?.ok_or_else(Error::missing)?;
    if let Some(target) = crate::parameters::target(result["goal"].as_str().unwrap()) {
        let preview_id: Option<String> = if result["state"] == "completed" {
            conn.query_row(
                "SELECT id FROM previews WHERE attempt_id=?1 AND input_revision=?2",
                params![aid, result["input_revision"].as_i64()],
                |row| row.get(0),
            )
            .optional()?
        } else {
            None
        };
        result["parameter_edit"] = json!({
            "parameter_id": target.parameter_id, "value": target.value,
            "result_preview_id": preview_id,
        });
        if let Some(event) =
            crate::parameters::acceptance(conn, result["session_id"].as_str().unwrap(), aid)?
        {
            result["submission_id"] = event["payload"]["submission_id"].clone();
            result["acceptance_event"] = event;
        }
    }
    Ok(result)
}

fn preview(conn: &Connection, pid: &str) -> Result<Value> {
    preview_rows(conn, "p.id=?1", [pid], true)?
        .pop()
        .ok_or_else(Error::missing)
}

pub(crate) fn review_previews(conn: &Connection, sid: &str, ids: &[String]) -> Result<Vec<Value>> {
    if ids.is_empty() {
        return Ok(Vec::new());
    }
    preview_rows(
        conn,
        "p.session_id=?1 AND p.id IN (SELECT value FROM json_each(?2))",
        params![sid, serde_json::to_string(ids)?],
        false,
    )
}

// Only fixed predicates are supplied here. Read the immutable binding, source
// pointer and sorted asset metadata in the same statement, never the blobs.
fn preview_rows(
    conn: &Connection,
    filter: &'static str,
    args: impl rusqlite::Params,
    full: bool,
) -> Result<Vec<Value>> {
    let source = if full { "p.source_python" } else { "NULL" };
    let mut stmt = conn.prepare(&format!(
        "SELECT p.id,p.session_id,s.model_uid,p.attempt_id,p.input_revision,p.base_preview_id,
                p.parameters,p.geometry_refs,p.sha256,length(p.stl),{source},
                b.cad_identity,b.manifest_sha256,c.commit_id,
                (SELECT json_group_array(json_object('name',name,'sha256',sha256,'byte_length',size,'media_type',media_type))
                 FROM (SELECT name,sha256,length(content) AS size,media_type FROM snapshot_artifacts
                       WHERE preview_id=p.id ORDER BY name))
         FROM previews p JOIN sessions s ON s.id=p.session_id
         LEFT JOIN preview_snapshots b ON b.preview_id=p.id
         LEFT JOIN preview_source_commits c ON c.preview_id=p.id
         WHERE {filter} ORDER BY p.rowid"
    ))?;
    let mut rows = stmt.query(args)?;
    let mut results = Vec::new();
    while let Some(row) = rows.next()? {
        let pid: String = row.get(0)?;
        let mut result = json!({"id":pid, "session_id":row.get::<_,String>(1)?,
            "model_uid":row.get::<_,String>(2)?, "attempt_id":row.get::<_,String>(3)?,
            "input_revision":row.get::<_,i64>(4)?, "base_preview_id":row.get::<_,Option<String>>(5)?,
            "parameters":parse(row.get(6)?)?, "geometry_refs":parse(row.get(7)?)?,
            "binding_status":"legacy_unverified", "cad_identity":null, "snapshot":null});
        let mut model = json!({"sha256":row.get::<_,String>(8)?, "byte_length":row.get::<_,i64>(9)?,
            "media_type":"model/stl", "download_url":format!("/v1/previews/{pid}/model.stl")});
        if full {
            result["source_python"] = json!(row.get::<_, String>(10)?);
            result["artifact"] = model.clone();
        }
        if let Some(identity) = row.get::<_, Option<String>>(11)? {
            let mut artifacts: Vec<Value> = serde_json::from_str(&row.get::<_, String>(14)?)?;
            for item in &mut artifacts {
                let name = item["name"].as_str().unwrap();
                item["download_url"] = json!(format!("/v1/previews/{pid}/artifacts/{name}"));
            }
            model["name"] = json!("model.stl");
            artifacts.push(model);
            result["binding_status"] = json!("bound");
            result["cad_identity"] = parse(identity)?;
            if let Some(commit) = row.get::<_, Option<String>>(13)? {
                result["source_commit_id"] = json!(commit);
            }
            result["snapshot"] = json!({"manifest_sha256":row.get::<_,String>(12)?, "artifacts":artifacts,
                "manifest_url":format!("/v1/previews/{pid}/artifacts/manifest.json")});
        }
        results.push(result);
    }
    Ok(results)
}

fn snapshot_binding(conn: &Connection, pid: &str) -> Result<Option<(Value, String)>> {
    Ok(conn
        .query_row(
            "SELECT cad_identity,manifest_sha256 FROM preview_snapshots WHERE preview_id=?1",
            [pid],
            |r| Ok((parse(r.get(0)?)?, r.get(1)?)),
        )
        .optional()?)
}

fn validate_cad_base(
    conn: &Connection,
    sid: &str,
    base: Option<&str>,
    snapshot: &crate::snapshot::ValidatedSnapshot,
    manifest_sha256: &str,
) -> Result<()> {
    let mismatch = |message| Error::new(422, "snapshot_mismatch", message);
    // A producer preview ID may be imported again, but cannot acquire different
    // bytes/identity in another API preview or another session.
    let known: Option<(Value,String)> = conn.query_row(
        "SELECT cad_identity,manifest_sha256 FROM preview_snapshots WHERE json_extract(cad_identity,'$.model_uid')=?1 AND json_extract(cad_identity,'$.part_id')=?2 AND json_extract(cad_identity,'$.preview_id')=?3 LIMIT 1",
        params![snapshot.identity["model_uid"].as_str(),snapshot.identity["part_id"].as_str(),snapshot.identity["preview_id"].as_str()],
        |r| Ok((parse(r.get(0)?)?,r.get(1)?))).optional()?;
    if let Some((identity, digest)) = known
        && (identity != snapshot.identity || digest != manifest_sha256)
    {
        return Err(mismatch(
            "CAD preview identity is already bound to a different immutable manifest",
        ));
    }
    // A session's CAD model/part cannot silently switch while its API model UID remains stable.
    let first: Option<Value> = conn.query_row(
        "SELECT s.cad_identity FROM preview_snapshots s JOIN previews p ON p.id=s.preview_id WHERE p.session_id=?1 ORDER BY p.rowid LIMIT 1",
        [sid], |r| parse(r.get(0)?)).optional()?;
    if let Some(identity) = first
        && (identity["model_uid"] != snapshot.identity["model_uid"]
            || identity["part_id"] != snapshot.identity["part_id"])
    {
        return Err(mismatch(
            "CAD model and part identity must remain consistent within a session",
        ));
    }
    match (base, snapshot.manifest["base_preview_id"].as_str()) {
        (None, None) => Ok(()),
        (Some(pid), Some(cad_base)) => {
            let Some((identity, _)) = snapshot_binding(conn, pid)? else {
                return Err(mismatch(
                    "A CAD base must reference a bound API preview, not legacy data",
                ));
            };
            if identity["preview_id"].as_str() != Some(cad_base)
                || identity["model_uid"] != snapshot.identity["model_uid"]
                || identity["part_id"] != snapshot.identity["part_id"]
            {
                return Err(mismatch(
                    "CAD base identity does not match the attempt's API base snapshot",
                ));
            }
            Ok(())
        }
        _ => Err(mismatch(
            "CAD base_preview_id and the attempt's API base must identify the same snapshot",
        )),
    }
}

pub(crate) fn fence(
    conn: &Connection,
    aid: &str,
    revision: i64,
    running_only: bool,
) -> Result<Value> {
    let a = attempt(conn, aid)?;
    let s = session(conn, a["session_id"].as_str().unwrap())?;
    let eligible_state = a["state"] == "running"
        || (!running_only && a["state"] == "completed" && pending_clarification(&a).is_none());
    if s["current_attempt_id"].as_str() != Some(aid)
        || s["input_revision"].as_i64() != Some(revision)
        || a["input_revision"].as_i64() != Some(revision)
        || !eligible_state
    {
        return Err(Error::new(
            409,
            "stale_attempt",
            "Attempt is no longer eligible for this write",
        ));
    }
    Ok(a)
}

pub(crate) fn finish_attempt(conn: &Connection, aid: &str, sid: &str, state: &str) -> Result<()> {
    finish_attempt_as(conn, aid, sid, state, state)
}

pub(crate) fn finish_attempt_as(
    conn: &Connection,
    aid: &str,
    sid: &str,
    state: &str,
    outcome: &str,
) -> Result<()> {
    conn.execute(
        "UPDATE attempts SET state=?1 WHERE id=?2",
        params![state, aid],
    )?;
    conn.execute("UPDATE sessions SET state='idle' WHERE id=?1", [sid])?;
    // A completed reply, archived result, superseding intent or new ask
    // consumes the old claim. A new ask is saved later in this transaction.
    if state != "failed" || crate::provider::questions::recoverable(conn, sid)?.is_none() {
        conn.execute("DELETE FROM model_questions WHERE session_id=?1", [sid])?;
    }
    event(
        conn,
        sid,
        aid,
        None,
        "attempt_finished",
        json!({"outcome":outcome}),
    )?;
    Ok(())
}

pub(crate) fn event(
    conn: &Connection,
    sid: &str,
    aid: &str,
    pid: Option<&str>,
    kind: &str,
    payload: Value,
) -> Result<Value> {
    conn.execute(
        "INSERT INTO events(session_id,attempt_id,preview_id,kind,payload) VALUES (?1,?2,?3,?4,?5)",
        params![sid, aid, pid, kind, payload.to_string()],
    )?;
    Ok(
        json!({"id":conn.last_insert_rowid(),"session_id":sid,"attempt_id":aid,"preview_id":pid,"kind":kind,"payload":payload}),
    )
}

pub(crate) fn validate_stl(bytes: &[u8]) -> Result<()> {
    let invalid = || {
        Error::new(
            422,
            "invalid_model",
            "Expected a nonempty STL with finite, nondegenerate triangles",
        )
    };
    // snapshot::budget already bounded the manufacturing STL before decoding.
    if bytes.is_empty() {
        return Err(invalid());
    }
    // Binary STL has an arbitrary 80-byte header, which may also start with
    // `solid `. stl_io otherwise misclassifies that header as ASCII. Identify
    // the exact binary layout first and normalize only the parser's copy;
    // snapshots and their digests always retain the producer's original bytes.
    let mut parser_bytes;
    let parse_bytes = if bytes.len() >= 84
        && 84 + 50 * u64::from(u32::from_le_bytes(bytes[80..84].try_into().unwrap()))
            == bytes.len() as u64
    {
        parser_bytes = bytes.to_vec();
        parser_bytes[..80].fill(0);
        &parser_bytes[..]
    } else {
        bytes
    };
    let mesh = stl_io::read_stl(&mut Cursor::new(parse_bytes)).map_err(|_| invalid())?;
    if mesh.faces.is_empty() {
        return Err(invalid());
    }
    for v in &mesh.vertices {
        if !v.0.iter().all(|x| x.is_finite()) {
            return Err(invalid());
        }
    }
    for face in &mesh.faces {
        if !face.normal.0.iter().all(|x| x.is_finite()) {
            return Err(invalid());
        }
        let [a, b, c] = face.vertices.map(|i| mesh.vertices[i].0.map(f64::from));
        let u = [b[0] - a[0], b[1] - a[1], b[2] - a[2]];
        let v = [c[0] - a[0], c[1] - a[1], c[2] - a[2]];
        let cross = [
            u[1] * v[2] - u[2] * v[1],
            u[2] * v[0] - u[0] * v[2],
            u[0] * v[1] - u[1] * v[0],
        ];
        if cross.iter().all(|x| *x == 0.0) {
            return Err(invalid());
        }
    }
    Ok(())
}

#[cfg(test)]
pub(crate) mod source_parameter_tests {
    use super::*;
    use crate::{
        snapshot::hash,
        source_edit::{BuildSource, SourceEdit, SourceGoal},
    };
    use std::collections::BTreeMap;

    // Storage/verified-Git fixture only: this test does not produce CAD geometry.
    pub(crate) fn declared_archive(declared: bool) -> (tempfile::TempDir, Store, String, String) {
        let data = tempfile::tempdir().unwrap();
        let store = Store::open(data.path().into()).unwrap();
        let sid = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        let imported = store
            .start_attempt(
                &sid,
                StartAttempt {
                    expected_input_revision: 0,
                    base_preview_id: None,
                    goal: "public source fixture".into(),
                },
            )
            .unwrap();
        let aid = imported["id"].as_str().unwrap();
        let pid = id();
        let mut sources = BTreeMap::from([
            (
                "dimensions.py",
                include_bytes!("../tests/fixtures/source_parameter_plate/dimensions.py").to_vec(),
            ),
            (
                "editable_parameters.py",
                include_bytes!("../tests/fixtures/source_parameter_plate/editable_parameters.py")
                    .to_vec(),
            ),
            (
                "model.py",
                include_bytes!("../tests/fixtures/source_parameter_plate/model.py").to_vec(),
            ),
        ]);
        if !declared {
            sources.remove("editable_parameters.py");
        }
        let inventory = sources
            .iter()
            .map(|(name, bytes)| {
                format!(
                    "{}: {{\"bytes\": {}, \"sha256\": {}}}",
                    serde_json::to_string(name).unwrap(),
                    bytes.len(),
                    serde_json::to_string(&hash(bytes)).unwrap()
                )
            })
            .collect::<Vec<_>>()
            .join(", ");
        let inventory = format!("{{{inventory}}}");
        let brep = b"storage fixture BREP bytes only".to_vec();
        let identity = json!({"model_uid":"public-source-fixture","part_id":"plate","version":"v1",
            "preview_id":"unit-base-cad","geometry_sha256":hash(&brep)});
        let index = serde_json::to_vec(
            &json!({"schema":"cad-geometry-index/v1","identity":identity,"units":"mm"}),
        )
        .unwrap();
        let manifest = serde_json::to_vec(
            &json!({"schema":"cad-sample-snapshot/v1","identity":identity,
            "source":{"sha256":hash(inventory.as_bytes())}, "artifacts": {
                "model.brep":{"sha256":hash(&brep),"bytes":brep.len()},
                "geometry-index.json":{"sha256":hash(&index),"bytes":index.len()}
            }}),
        )
        .unwrap();
        sources.insert("inventory.json", inventory.into_bytes());
        {
            let conn = store.connection().unwrap();
            conn.execute("INSERT INTO previews(id,session_id,attempt_id,input_revision,source_python,parameters,geometry_refs,stl,sha256) VALUES (?1,?2,?3,1,'fixture','{}','[]',x'00','test')",params![pid,sid,aid]).unwrap();
            conn.execute("INSERT INTO preview_snapshots(preview_id,cad_identity,manifest_sha256) VALUES (?1,?2,?3)",params![pid,identity.to_string(),hash(&manifest)]).unwrap();
            for (name, bytes) in sources
                .iter()
                .map(|(name, bytes)| (format!("source/{name}"), bytes))
                .chain([
                    ("manifest.json".into(), &manifest),
                    ("model.brep".into(), &brep),
                    ("geometry-index.json".into(), &index),
                ])
            {
                conn.execute("INSERT INTO snapshot_artifacts(preview_id,name,content,sha256,media_type) VALUES (?1,?2,?3,?4,'text/plain')",params![pid,name,bytes,hash(bytes)]).unwrap();
            }
            let commit = crate::source_git::archive(store.root(), &conn, &pid).unwrap();
            conn.execute(
                "INSERT INTO preview_source_commits(preview_id,commit_id) VALUES (?1,?2)",
                params![pid, commit],
            )
            .unwrap();
            conn.execute(
                "UPDATE sessions SET current_preview_id=?1 WHERE id=?2",
                params![pid, sid],
            )
            .unwrap();
        }
        store
            .finish(
                aid,
                FinishAttempt {
                    input_revision: 1,
                    outcome: Outcome::Completed,
                },
            )
            .unwrap();
        (data, store, sid, pid)
    }
    fn parameter(value: f64) -> ParameterEdit {
        ParameterEdit {
            parameter_id: "opening_radius_mm".into(),
            value,
        }
    }
    fn request(base: &str, revision: i64, value: f64) -> StartParameterEdit {
        StartParameterEdit {
            expected_input_revision: revision,
            base_preview_id: base.into(),
            parameter: parameter(value),
        }
    }

    #[test]
    fn existing_archive_without_declaration_is_read_only_and_unsupported() {
        let (_data, store, sid, base) = declared_archive(false);
        let before = store.artifact(&base, "source/dimensions.py").unwrap().0;
        let commit = crate::source_git::source_commit(&store.connection().unwrap(), &base).unwrap();
        assert_eq!(
            store.editable_parameters(&base).unwrap(),
            json!({"preview_id":base,"profile":null,"parameters":[]})
        );
        assert_eq!(
            store
                .parameter_edit_goal(&sid, request(&base, 1, 4.5))
                .err()
                .unwrap()
                .code,
            "parameters_unsupported"
        );
        assert_eq!(store.session(&sid).unwrap()["input_revision"], 1);
        assert!(
            store
                .artifact(&base, "source/editable_parameters.py")
                .is_err()
        );
        assert_eq!(
            store.artifact(&base, "source/dimensions.py").unwrap().0,
            before
        );
        assert_eq!(
            crate::source_git::source_commit(&store.connection().unwrap(), &base).unwrap(),
            commit
        );
    }

    #[test]
    fn source_parameter_acceptance_recomputes_binding_and_freezes_selected_commit() {
        let (_data, store, sid, base) = declared_archive(true);
        let before = store.artifact(&base, "source/dimensions.py").unwrap().0;
        let declared = store.editable_parameters(&base).unwrap();
        assert_eq!(declared["profile"], crate::source_parameters::PROFILE);
        assert_eq!(declared["parameters"][0]["value"], 4.0);
        for value in [4.0, 4.1, 8.25] {
            assert!(
                store
                    .parameter_edit_goal(&sid, request(&base, 1, value))
                    .is_err()
            );
        }
        let other = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        assert!(
            store
                .parameter_edit_goal(&other, request(&base, 0, 4.5))
                .is_err()
        );
        let accepted = store
            .parameter_edit_goal(&sid, request(&base, 1, 4.5))
            .unwrap();
        let mut goal = SourceGoal::read(&accepted.goal).unwrap();
        assert_eq!(goal.parameter, Some(parameter(4.5)));
        assert!(goal.message.is_none() && goal.text.is_none());
        let commit = goal.source_commit_id.clone();
        assert_eq!(
            Some(commit.clone()),
            crate::source_git::source_commit(&store.connection().unwrap(), &base).unwrap()
        );
        goal.edits = vec![SourceEdit::Replace {
            path: "dimensions.py".into(),
            before: "RADIUS_MM = 4.0".into(),
            after: "RADIUS_MM = 6.0".into(),
        }];
        assert!(
            store
                .start_attempt(
                    &sid,
                    StartAttempt {
                        expected_input_revision: 1,
                        base_preview_id: Some(base.clone()),
                        goal: serde_json::to_string(&goal).unwrap()
                    }
                )
                .is_err()
        );
        assert_eq!(store.session(&sid).unwrap()["input_revision"], 1);
        let attempt = store.start_attempt(&sid, accepted).unwrap();
        assert_eq!(
            attempt["parameter_edit"],
            json!({"parameter_id":"opening_radius_mm","value":4.5,"result_preview_id":null})
        );
        assert_eq!(
            store.artifact(&base, "source/dimensions.py").unwrap().0,
            before
        );
        assert_eq!(
            store
                .parameter_edit_goal(&sid, request(&base, 1, 4.5))
                .err()
                .unwrap()
                .code,
            "revision_conflict"
        );
        assert_eq!(
            store
                .parameter_edit_goal(&sid, request(&base, 2, 4.5))
                .err()
                .unwrap()
                .code,
            "agent_busy"
        );
        assert_eq!(store.session(&sid).unwrap()["input_revision"], 2);
    }

    #[test]
    fn correction_stays_on_original_base_and_build_changes_only_one_literal() {
        let (_data, store, sid, base) = declared_archive(true);
        let accepted = store
            .parameter_edit_goal(&sid, request(&base, 1, 4.5))
            .unwrap();
        let first = store.start_attempt(&sid, accepted).unwrap();
        let aid = first["id"].as_str().unwrap();
        assert_eq!(
            store
                .correct_parameter_edit(
                    aid,
                    CorrectParameterEdit {
                        input_revision: 2,
                        parameter: parameter(4.5)
                    }
                )
                .err()
                .unwrap()
                .code,
            "parameter_unchanged"
        );
        let next = store
            .correct_parameter_edit(
                aid,
                CorrectParameterEdit {
                    input_revision: 2,
                    parameter: parameter(4.75),
                },
            )
            .unwrap();
        assert_eq!(next["base_preview_id"], base);
        assert_eq!(next["parameter_edit"]["value"], 4.75);
        assert_eq!(next["input_revision"], 3);
        assert_eq!(store.attempt(aid).unwrap()["state"], "superseded");
        let old = SourceGoal::read(first["goal"].as_str().unwrap()).unwrap();
        let goal = SourceGoal::read(next["goal"].as_str().unwrap()).unwrap();
        assert_eq!(old.source_commit_id, goal.source_commit_id);
        let original =
            String::from_utf8(store.artifact(&base, "source/dimensions.py").unwrap().0).unwrap();
        let updated = goal.edits[0].apply(Some(&original)).unwrap();
        assert_eq!(updated, original.replacen("4.0", "4.75", 1));
        let files = BTreeMap::from([("dimensions.py".into(), updated)]);
        let next_id = next["id"].as_str().unwrap();
        let job = store
            .source_build_job(
                next_id,
                BuildSource {
                    tool_call_id: None,
                    input_revision: 3,
                    files: files.clone(),
                },
            )
            .unwrap();
        assert_eq!(job.files.len(), 3);
        assert_eq!(job.files["dimensions.py"], files["dimensions.py"]);
        let diff_base = job.parameter_diff_base.as_ref().unwrap();
        assert_eq!(diff_base.identity["preview_id"], "unit-base-cad");
        assert_eq!(
            diff_base.brep_sha256,
            hash(b"storage fixture BREP bytes only")
        );
        use base64::{Engine, engine::general_purpose::STANDARD};
        assert_eq!(
            STANDARD.decode(&diff_base.brep_base64).unwrap(),
            b"storage fixture BREP bytes only"
        );
        let mut forged = files.clone();
        forged.insert("model.py".into(), "wrong".into());
        assert!(
            store
                .source_build_job(
                    next_id,
                    BuildSource {
                        tool_call_id: None,
                        input_revision: 3,
                        files: forged
                    }
                )
                .is_err()
        );
        assert_eq!(
            store
                .source_build_job(
                    aid,
                    BuildSource {
                        tool_call_id: None,
                        input_revision: 2,
                        files: Default::default()
                    }
                )
                .err()
                .unwrap()
                .code,
            "stale_attempt"
        );
        assert_eq!(
            store.editable_parameters(&base).unwrap()["parameters"][0]["value"],
            4.0
        );
        assert_eq!(
            store.artifact(&base, "source/dimensions.py").unwrap().0,
            original.as_bytes()
        );
        // Ordinary direct source edits retain the previous private job shape.
        store
            .finish(
                next_id,
                FinishAttempt {
                    input_revision: 3,
                    outcome: Outcome::Failed,
                },
            )
            .unwrap();
        let mut ordinary = SourceGoal::read(next["goal"].as_str().unwrap()).unwrap();
        ordinary.parameter = None;
        let ordinary = store
            .start_attempt(
                &sid,
                StartAttempt {
                    expected_input_revision: 3,
                    base_preview_id: Some(base),
                    goal: serde_json::to_string(&ordinary).unwrap(),
                },
            )
            .unwrap();
        let job = store
            .source_build_job(
                ordinary["id"].as_str().unwrap(),
                BuildSource {
                    tool_call_id: None,
                    input_revision: 4,
                    files,
                },
            )
            .unwrap();
        assert!(
            serde_json::to_value(job)
                .unwrap()
                .get("parameter_diff_base")
                .is_none()
        );
    }
}

#[cfg(test)]
mod tool_timing_event_tests {
    use super::*;
    use crate::operation_trace::{StageClock, ToolName, ToolStatus};

    fn active_source() -> (tempfile::TempDir, Store, String, String) {
        let directory = tempfile::tempdir().unwrap();
        let store = Store::open(directory.path().into()).unwrap();
        let sid = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        let a = store
            .start_attempt(
                &sid,
                StartAttempt {
                    expected_input_revision: 0,
                    base_preview_id: None,
                    goal: "event boundary fixture".into(),
                },
            )
            .unwrap();
        let aid = a["id"].as_str().unwrap().to_owned();
        // Exercise event admission only; this fixture does not import source or CAD.
        let goal = json!({"command":crate::source_edit::COMMAND,
            "source_commit_id":"a".repeat(40),"text":"开口半径改为 12 mm"});
        store
            .connection()
            .unwrap()
            .execute(
                "UPDATE attempts SET goal=?1 WHERE id=?2",
                params![goal.to_string(), aid],
            )
            .unwrap();
        (directory, store, sid, aid)
    }

    fn list_input() -> EventInput {
        serde_json::from_value(
            json!({"input_revision":1,"message":"listed","stage":"source_tool",
            "source_tool":{"tool":"list_source","source_commit_id":"a".repeat(40),"file_count":1}}),
        )
        .unwrap()
    }

    #[test]
    fn tool_timing_events_preserve_legacy_and_record_only_matching_completed_tools() {
        let (_dir, store, sid, aid) = active_source();
        let legacy = store.append_event(&aid, list_input()).unwrap();
        assert!(legacy["payload"].get("tool_timing").is_none());
        let mut input = list_input();
        input.tool_timing =
            Some(StageClock::start().tool(ToolName::ListSource, ToolStatus::Completed));
        let expected = serde_json::to_value(&input.tool_timing).unwrap();
        let recorded = store.append_event(&aid, input).unwrap();
        assert_eq!(recorded["payload"]["tool_timing"], expected);
        let before = store.events(&sid, 0).unwrap();
        for (tool, status) in [
            (ToolName::ReadSource, ToolStatus::Completed),
            (ToolName::ListSource, ToolStatus::Started),
            (ToolName::ListSource, ToolStatus::Failed),
        ] {
            let mut input = list_input();
            input.tool_timing = Some(StageClock::start().tool(tool, status));
            assert_eq!(store.append_event(&aid, input).unwrap_err().status, 422);
        }
        assert_eq!(store.events(&sid, 0).unwrap(), before);
    }

    #[test]
    fn tool_timing_build_only_accepts_start_and_never_relabels_a_clarification() {
        let (_dir, store, sid, aid) = active_source();
        let mut build: EventInput = serde_json::from_value(json!({"input_revision":1,
            "message":"building","stage":"cad_build"}))
        .unwrap();
        build.tool_timing =
            Some(StageClock::start().tool(ToolName::BuildSource, ToolStatus::Started));
        let started = store.append_event(&aid, build).unwrap();
        assert_eq!(started["payload"]["tool_timing"]["status"], "started");
        assert!(started["payload"]["tool_timing"]["elapsed_ms"].is_null());
        let before = store.events(&sid, 0).unwrap();
        let mut build: EventInput = serde_json::from_value(json!({"input_revision":1,
            "message":"building","stage":"cad_build"}))
        .unwrap();
        build.tool_timing =
            Some(StageClock::start().tool(ToolName::BuildSource, ToolStatus::Completed));
        assert_eq!(store.append_event(&aid, build).unwrap_err().status, 422);
        let need = ClarificationNeed::SourceQuestion;
        let input = EventInput {
            input_revision: 1,
            preview_id: None,
            message: "Which face?".into(),
            stage: Some(ProgressStage::ModelReply),
            clarification: Some(need),
            source_tool: None,
            tool_timing: Some(
                StageClock::start().tool(ToolName::ReadSource, ToolStatus::Completed),
            ),
        };
        assert_eq!(store.append_event(&aid, input).unwrap_err().status, 422);
        assert_eq!(store.events(&sid, 0).unwrap(), before);
        assert_eq!(store.attempt(&aid).unwrap()["state"], "running");
    }
}
