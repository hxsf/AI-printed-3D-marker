//! Initial-project actions in the managed Agent's local decision protocol.
use crate::{
    contract::{ClarificationNeed, EventInput, ProgressStage, pending_clarification},
    source_project::{ProjectDimensions, ProjectGoal},
    store::{Error, Result, Store, fence, finish_attempt},
};
use rusqlite::{Connection, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{io, path::Path, process::Stdio, time::Duration};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

const COMMAND: &str = "plan_initial_source_project";
const CHECKPOINT: &str = "initial-source-project/v1";

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ProjectDialogue {
    command: String,
    pub(crate) message_id: i64,
    pub(crate) clarification_of: Option<String>,
}

impl ProjectDialogue {
    pub(crate) fn new(message_id: i64, clarification_of: Option<String>) -> Self {
        Self {
            command: COMMAND.into(),
            message_id,
            clarification_of,
        }
    }

    pub fn read(goal: &str) -> Option<Self> {
        serde_json::from_str::<Self>(goal)
            .ok()
            .filter(|goal| goal.command == COMMAND)
    }

    pub(crate) fn reserved(goal: &str) -> bool {
        serde_json::from_str::<Value>(goal).is_ok_and(|value| value["command"] == COMMAND)
    }
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum ProjectAction {
    Create { dimensions: ProjectDimensions },
    Ask { need: ClarificationNeed },
    NoAction,
}

/// Execute the explicitly configured local decision program with the same bounded
/// protocol used by the managed Agent. No provider credentials or tool output are
/// inherited or included in errors.
pub async fn decide_local(executable: &Path, observation: &[u8]) -> io::Result<ProjectAction> {
    decide_typed(executable, observation).await
}

pub(crate) async fn decide_typed<T: serde::de::DeserializeOwned>(
    executable: &Path,
    observation: &[u8],
) -> io::Result<T> {
    let output = tokio::time::timeout(Duration::from_secs(15), async {
        let mut child = tokio::process::Command::new(executable)
            .env_clear()
            .env("PATH", "/usr/local/bin:/usr/bin:/bin")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()?;
        let mut input = child.stdin.take().unwrap();
        let mut stdout = child.stdout.take().unwrap().take(4097);
        let mut output = Vec::new();
        tokio::try_join!(
            async move {
                input.write_all(observation).await?;
                input.shutdown().await
            },
            stdout.read_to_end(&mut output)
        )?;
        drop(stdout);
        if output.len() > 4096 || !child.wait().await?.success() {
            return Err(io::Error::other("Initial project decision failed"));
        }
        Ok(output)
    })
    .await
    .map_err(|_| {
        io::Error::new(
            io::ErrorKind::TimedOut,
            "Initial project decision timed out",
        )
    })??;
    serde_json::from_slice(&output).map_err(|_| {
        io::Error::new(
            io::ErrorKind::InvalidData,
            "Invalid initial project decision",
        )
    })
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ProjectDecisionInput {
    pub input_revision: i64,
    pub decision: ProjectAction,
}

pub fn accepted_project(checkpoint: &Value) -> Option<ProjectGoal> {
    (checkpoint["schema"] == CHECKPOINT)
        .then(|| ProjectGoal::read_frozen_initial(checkpoint["project"].clone()))
        .flatten()
}

impl ProjectGoal {
    pub(crate) fn for_attempt(attempt: &Value) -> Option<Self> {
        let goal = attempt["goal"].as_str()?;
        Self::read(goal).or_else(|| {
            ProjectDialogue::read(goal)?;
            accepted_project(&attempt["checkpoint"])
        })
    }
}

impl Store {
    pub(crate) fn project_observation(&self, id: &str) -> Result<Value> {
        let conn = self.connection()?;
        self.project_observation_in(&conn, id)
    }

    pub(crate) fn project_observation_in(&self, conn: &Connection, id: &str) -> Result<Value> {
        let revision: i64 = conn.query_row(
            "SELECT input_revision FROM attempts WHERE id=?1",
            [id],
            |row| row.get(0),
        )?;
        let attempt = fence(conn, id, revision, true)?;
        let goal = ProjectDialogue::read(attempt["goal"].as_str().unwrap())
            .ok_or_else(|| Error::invalid("No initial project dialogue for this attempt"))?;
        let sid = attempt["session_id"].as_str().unwrap();
        let message = |message_id| -> Result<String> {
            Ok(conn.query_row(
                "SELECT text FROM conversation_messages WHERE session_id=?1 AND id=?2",
                params![sid, message_id],
                |row| row.get(0),
            )?)
        };
        let clarification = if let Some(prior_id) = goal.clarification_of {
            let prior = crate::store::attempt(conn, &prior_id)?;
            let origin = ProjectDialogue::read(prior["goal"].as_str().unwrap());
            let need = pending_clarification(&prior).filter(|need| need.is_initial_project());
            match (origin, need) {
                (Some(origin), Some(need))
                    if prior["session_id"] == sid
                        && origin.message_id < goal.message_id
                        && prior["input_revision"]
                            .as_i64()
                            .is_some_and(|prior| prior < revision) =>
                {
                    let mut answer = json!({
                        "attempt_id": prior_id, "input_revision": prior["input_revision"],
                        "message_id": origin.message_id, "text": message(origin.message_id)?,
                        "need": need, "question": need.question(),
                    });
                    let checkpoint = &prior["checkpoint"];
                    if checkpoint["provider_tool"].is_string() {
                        answer["tool"] = checkpoint["provider_tool"].clone();
                        answer["question"] = checkpoint["question"].clone();
                        answer["known_mm"] = checkpoint["known_mm"].clone();
                        answer["missing"] = checkpoint["missing"].clone();
                    }
                    answer
                }
                _ => {
                    return Err(Error::reference(
                        "Initial project clarification lost its message binding",
                    ));
                }
            }
        } else {
            Value::Null
        };
        Ok(json!({
            "schema": "initial-source-project-observation/v1",
            "session_id": sid, "input_revision": revision, "message_id": goal.message_id,
            "text": message(goal.message_id)?, "clarification": clarification,
        }))
    }

    pub(crate) fn accept_project_decision(
        &self,
        id: &str,
        input: ProjectDecisionInput,
    ) -> Result<Option<ProjectGoal>> {
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        // Managed source-agent builds keep the existing project wire format.
        let accepted = self.accept_decision(&tx, id, input, ProjectDimensions::goal)?;
        tx.commit()?;
        Ok(accepted)
    }

    pub(crate) fn accept_worker_project_decision_in(
        &self,
        conn: &Connection,
        id: &str,
        input: ProjectDecisionInput,
    ) -> Result<Option<ProjectGoal>> {
        // Both local and configured-model Worker admissions freeze the same
        // installed declaration in the job's existing write transaction.
        self.accept_decision(conn, id, input, ProjectDimensions::worker_goal)
    }

    fn accept_decision(
        &self,
        conn: &Connection,
        id: &str,
        input: ProjectDecisionInput,
        freeze: fn(&ProjectDimensions) -> Result<ProjectGoal>,
    ) -> Result<Option<ProjectGoal>> {
        let revision = input.input_revision;
        if let ProjectAction::Ask { need } = input.decision {
            if !need.is_initial_project() {
                return Err(Error::invalid("Expected an initial project clarification"));
            }
            self.append_event_in(
                conn,
                id,
                EventInput {
                    input_revision: revision,
                    stage: Some(ProgressStage::ScriptedReply),
                    message: need.question().into(),
                    clarification: Some(need),
                    preview_id: None,
                    source_tool: None,
                    tool_timing: None,
                },
            )?;
            return Ok(None);
        }

        let attempt = fence(conn, id, revision, true)?;
        if ProjectDialogue::read(attempt["goal"].as_str().unwrap()).is_none()
            || !attempt["checkpoint"].is_null()
        {
            return Err(Error::invalid(
                "Expected an unresolved initial project dialogue",
            ));
        }
        let accepted = if let ProjectAction::Create { dimensions } = input.decision {
            let project = freeze(&dimensions)?;
            let checkpoint = json!({"schema": CHECKPOINT, "project": project});
            conn.execute(
                "UPDATE attempts SET checkpoint=?1 WHERE id=?2",
                params![checkpoint.to_string(), id],
            )?;
            Some(project)
        } else {
            finish_attempt(
                conn,
                id,
                attempt["session_id"].as_str().unwrap(),
                "completed",
            )?;
            None
        };
        Ok(accepted)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    fn local_program(body: &str) -> (tempfile::TempDir, std::path::PathBuf) {
        let directory = tempfile::tempdir().unwrap();
        let executable = directory.path().join("decision");
        std::fs::write(&executable, format!("#!/bin/sh\n{body}\n")).unwrap();
        std::fs::set_permissions(&executable, std::fs::Permissions::from_mode(0o700)).unwrap();
        (directory, executable)
    }

    #[tokio::test]
    async fn local_decision_receives_exact_stdin_without_inherited_environment() {
        let (_directory, executable) = local_program(
            "input=$(cat)\n[ \"$input\" = 'bounded observation' ] || exit 2\n\
             [ \"$PATH\" = '/usr/local/bin:/usr/bin:/bin' ] || exit 3\n\
             [ -z \"${HOME+x}\" ] || exit 4\n\
             printf '\"no_action\"'",
        );
        let result = decide_local(&executable, b"bounded observation")
            .await
            .unwrap();
        assert!(matches!(result, ProjectAction::NoAction));
    }

    #[tokio::test]
    async fn local_decision_accepts_exact_output_limit() {
        let (_directory, executable) =
            local_program("cat >/dev/null\nprintf '%4085s\"no_action\"' ''");
        let result = decide_local(&executable, b"{}").await.unwrap();
        assert!(matches!(result, ProjectAction::NoAction));
    }

    #[tokio::test]
    async fn local_decision_rejects_oversized_invalid_and_failed_output() {
        for (program, expected_kind) in [
            ("printf '%4097s' x", io::ErrorKind::Other),
            ("printf 'not-json'", io::ErrorKind::InvalidData),
            ("printf '\"no_action\"'; exit 7", io::ErrorKind::Other),
        ] {
            let (_directory, executable) = local_program(&format!("cat >/dev/null\n{program}"));
            let error = match decide_local(&executable, b"{}").await {
                Ok(_) => panic!("invalid decision was accepted"),
                Err(error) => error,
            };
            assert_eq!(error.kind(), expected_kind);
            assert!(!error.to_string().contains("not-json"));
        }
    }
}
