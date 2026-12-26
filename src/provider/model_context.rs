//! Explicit user defaults. Project membership comes from SQLite, never a
//! project ID in a chat message. Nothing here is an execution permission.
use super::{Provider, Selection};
use crate::{
    api::run,
    snapshot::hash,
    store::{Error, Result, Store},
};
use axum::{
    Extension, Json,
    body::Bytes,
    extract::{Path, State},
    http::HeaderMap,
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::Deserialize;
use serde_json::{Value, json};
use std::sync::Arc;

#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
enum Action {
    Read {},
    SaveProject {
        revision: String,
        project_note: String,
        use_preferences: bool,
    },
    SavePreferences {
        revision: String,
        preferences: String,
    },
}

fn clean(value: &str, limit: usize) -> Result<&str> {
    if value.chars().count() > limit
        || value
            .chars()
            .any(|c| c.is_control() && !matches!(c, '\t' | '\r' | '\n'))
    {
        return Err(Error::invalid("请检查约定或偏好的字数与控制字符。"));
    }
    Ok(value.trim())
}

// Only the unlocked settings editor may see a disabled preference. The
// model projection below never reads preferences from a non-participating project.
fn settings(conn: &Connection, pid: &str) -> Result<Value> {
    let (note, enabled, prefs): (String, bool, String) = conn
        .query_row(
            "SELECT coalesce(c.note,''), coalesce(c.use_preferences,0), coalesce(g.preferences,'')
         FROM projects p LEFT JOIN project_model_context c USING(project_id)
         LEFT JOIN modeling_preferences g ON g.id=1 WHERE p.project_id=?1",
            [pid],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?
        .ok_or_else(Error::missing)?;
    let revision = hash(&serde_json::to_vec(&(pid, &note, enabled, &prefs))?);
    Ok(
        json!({"project_id":pid, "revision":revision, "project_note":note,
              "use_preferences":enabled, "preferences":prefs}),
    )
}

fn apply(store: &Store, pid: &str, action: Action) -> Result<Value> {
    let mut conn = store.connection()?;
    let expected = match &action {
        Action::Read {} => return settings(&conn, pid),
        Action::SaveProject { revision, .. } | Action::SavePreferences { revision, .. } => revision,
    };
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let current = settings(&tx, pid)?;
    if current["revision"].as_str() != Some(expected.as_str()) {
        return Err(Error::new(
            409,
            "model_context_changed",
            "约定或偏好已更新，请刷新后核对。",
        ));
    }
    match action {
        Action::SaveProject {
            project_note,
            use_preferences,
            ..
        } => {
            let note = clean(&project_note, 600)?;
            if use_preferences && current["preferences"] == "" {
                return Err(Error::invalid("请先保存通用偏好。"));
            }
            if note.is_empty() && !use_preferences {
                tx.execute(
                    "DELETE FROM project_model_context WHERE project_id=?1",
                    [pid],
                )?;
            } else {
                tx.execute(
                    "INSERT INTO project_model_context(project_id,note,use_preferences) VALUES (?1,?2,?3)
                     ON CONFLICT(project_id) DO UPDATE SET note=excluded.note, use_preferences=excluded.use_preferences",
                    params![pid, note, use_preferences],
                )?;
            }
        }
        Action::SavePreferences { preferences, .. } => {
            let text = clean(&preferences, 300)?;
            if text.is_empty() {
                // A later preference must never silently restore earlier opt-ins.
                tx.execute(
                    "UPDATE project_model_context SET use_preferences=0 WHERE use_preferences=1",
                    [],
                )?;
                tx.execute("DELETE FROM modeling_preferences WHERE id=1", [])?;
            } else {
                tx.execute(
                    "INSERT INTO modeling_preferences(id,preferences) VALUES(1,?1)
                     ON CONFLICT(id) DO UPDATE SET preferences=excluded.preferences",
                    [text],
                )?;
            }
        }
        Action::Read {} => unreachable!(),
    }
    let saved = settings(&tx, pid)?;
    tx.commit()?;
    Ok(saved)
}

pub(crate) async fn handle(
    State(store): State<Arc<Store>>,
    Extension(provider): Extension<Provider>,
    Path(pid): Path<String>,
    headers: HeaderMap,
    body: Bytes,
) -> Result<Json<Value>> {
    Provider::authorize_workbench(Some(&provider), &headers)?;
    let action = serde_json::from_slice(&body).map_err(|_| Error::invalid("约定设置格式错误。"))?;
    Ok(Json(
        run(store, move |store| apply(store, &pid, action)).await?,
    ))
}

impl Selection {
    /// Called in the transaction accepting this message. Capture only the
    /// effective text in memory for this turn, with no transcript or asset lookup.
    pub(crate) fn bind_defaults(&mut self, conn: &Connection, sid: &str) -> Result<Option<Value>> {
        let row: Option<(String, Option<String>)> = conn
            .query_row(
                "SELECT c.note, g.preferences FROM project_sessions s
             JOIN project_model_context c USING(project_id)
             LEFT JOIN modeling_preferences g ON g.id=1 AND c.use_preferences=1
             WHERE s.session_id=?1",
                [sid],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?;
        self.defaults = row.and_then(|(note, prefs)| {
            let mut data = serde_json::Map::new();
            if !note.is_empty() {
                data.insert("project_note".into(), Value::String(note));
            }
            if let Some(text) = prefs {
                data.insert("preferences".into(), Value::String(text));
            }
            (!data.is_empty()).then_some(Value::Object(data))
        });
        Ok(self.defaults.as_ref().map(|data| {
            json!({
                "project_note":data.get("project_note").is_some(),
                "preferences":data.get("preferences").is_some(),
            })
        }))
    }
}
