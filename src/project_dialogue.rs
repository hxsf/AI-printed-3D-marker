//! The immutable conversation message that starts a managed source project.
use serde::{Deserialize, Serialize};
use serde_json::Value;
const COMMAND: &str = "plan_initial_source_project";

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
