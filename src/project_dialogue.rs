//! Initial-project actions in the managed Agent's local decision protocol.
use crate::{
    contract::{ClarificationNeed, EventInput, ProgressStage, pending_clarification},
    source_project::{ProjectDimensions, ProjectGoal},
    store::{Error, Result, Store, fence, finish_attempt},
};
use rusqlite::{TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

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

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ProjectDecisionInput {
    pub input_revision: i64,
    pub decision: ProjectAction,
}

pub fn accepted_project(checkpoint: &Value) -> Option<ProjectGoal> {
    (checkpoint["schema"] == CHECKPOINT)
        .then(|| ProjectGoal::read(&checkpoint["project"].to_string()))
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
        let revision: i64 = conn.query_row(
            "SELECT input_revision FROM attempts WHERE id=?1",
            [id],
            |row| row.get(0),
        )?;
        let attempt = fence(&conn, id, revision, true)?;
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
            let prior = crate::store::attempt(&conn, &prior_id)?;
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
                    json!({
                        "attempt_id": prior_id, "input_revision": prior["input_revision"],
                        "message_id": origin.message_id, "text": message(origin.message_id)?,
                        "need": need, "question": need.question(),
                    })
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
        let revision = input.input_revision;
        if let ProjectAction::Ask { need } = input.decision {
            if !need.is_initial_project() {
                return Err(Error::invalid("Expected an initial project clarification"));
            }
            self.append_event(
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

        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let attempt = fence(&tx, id, revision, true)?;
        if ProjectDialogue::read(attempt["goal"].as_str().unwrap()).is_none()
            || !attempt["checkpoint"].is_null()
        {
            return Err(Error::invalid(
                "Expected an unresolved initial project dialogue",
            ));
        }
        let accepted = if let ProjectAction::Create { dimensions } = input.decision {
            let project = dimensions.goal()?;
            let checkpoint = json!({"schema": CHECKPOINT, "project": project});
            tx.execute(
                "UPDATE attempts SET checkpoint=?1 WHERE id=?2",
                params![checkpoint.to_string(), id],
            )?;
            Some(project)
        } else {
            finish_attempt(
                &tx,
                id,
                attempt["session_id"].as_str().unwrap(),
                "completed",
            )?;
            None
        };
        tx.commit()?;
        Ok(accepted)
    }
}
