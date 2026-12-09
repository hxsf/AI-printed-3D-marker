//! One write session per source branch. SQLite orders all Git ref updates.
use crate::{
    source_git::{branch_ref, project_branch, source_commit, verified_source},
    store::{Error, Result, Store, session},
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::Deserialize;
use serde_json::{Value, json};
use std::path::Path;
use uuid::Uuid;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ForkInput {
    request_id: String,
    preview_id: Option<String>,
    release_id: Option<String>,
}

struct Branch {
    repository: String,
    origin_session: Option<String>,
    seed: Option<String>,
    release: Option<String>,
    synced: Option<String>,
    head_preview: String,
    head_commit: String,
}

fn read(conn: &Connection, sid: &str) -> Result<Option<Branch>> {
    Ok(conn
        .query_row(
            "SELECT b.repository_uid,b.forked_from_session_id,b.forked_from_preview_id,
                b.forked_from_release_id,b.synced_commit_id,s.current_preview_id,c.commit_id
         FROM source_branches b JOIN sessions s ON s.id=b.session_id
         LEFT JOIN preview_source_commits c ON c.preview_id=s.current_preview_id
         WHERE b.session_id=?1",
            [sid],
            |row| {
                Ok(Branch {
                    repository: row.get(0)?,
                    origin_session: row.get(1)?,
                    seed: row.get(2)?,
                    release: row.get(3)?,
                    synced: row.get(4)?,
                    head_preview: row.get(5)?,
                    head_commit: row.get(6)?,
                })
            },
        )
        .optional()?)
}

fn view(conn: &Connection, sid: &str, branch: Branch) -> Result<Value> {
    let origin = if let Some(seed) = branch.seed.as_deref() {
        json!({
            "session_id": branch.origin_session, "preview_id": seed, "release_id": branch.release,
            "source_commit_id": source_commit(conn, seed)?,
        })
    } else {
        Value::Null
    };
    Ok(json!({
        "session_id": sid, "repository_uid": branch.repository, "git_ref": branch_ref(sid),
        "head_preview_id": branch.head_preview, "head_commit_id": branch.head_commit,
        "forked_from": origin,
    }))
}

pub(crate) fn sync_branch(root: &Path, conn: &Connection, sid: &str) -> Result<()> {
    if let Some(branch) = read(conn, sid)? {
        project_branch(
            root,
            &branch.repository,
            sid,
            branch.synced.as_deref(),
            &branch.head_commit,
        )?;
        if branch.synced.as_deref() != Some(&branch.head_commit) {
            conn.execute(
                "UPDATE source_branches SET synced_commit_id=?1 WHERE session_id=?2",
                params![branch.head_commit, sid],
            )?;
        }
    }
    Ok(())
}

pub(crate) fn recover_pending(root: &Path, conn: &mut Connection) -> Result<()> {
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let sessions = {
        let mut query = tx.prepare(
            "SELECT b.session_id FROM source_branches b JOIN sessions s ON s.id=b.session_id
             LEFT JOIN preview_source_commits c ON c.preview_id=s.current_preview_id
             WHERE b.synced_commit_id IS NOT c.commit_id",
        )?;
        query
            .query_map([], |row| row.get::<_, String>(0))?
            .collect::<rusqlite::Result<Vec<_>>>()?
    };
    for sid in sessions {
        if let Err(error) = sync_branch(root, &tx, &sid) {
            eprintln!("CAD source branch recovery pending: {}", error.code);
        }
    }
    tx.commit()?;
    Ok(())
}

pub(crate) fn sync_committed(root: &Path, conn: &mut Connection, sessions: &[&str]) -> Result<()> {
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    for sid in sessions {
        sync_branch(root, &tx, sid)?;
    }
    tx.commit()?;
    Ok(())
}

fn head(conn: &Connection, sid: &str) -> Result<Option<String>> {
    Ok(read(conn, sid)?.map(|branch| branch.head_preview))
}

pub(crate) fn fork_seed(conn: &Connection, sid: &str) -> Result<Option<String>> {
    Ok(conn
        .query_row(
            "SELECT forked_from_preview_id FROM source_branches WHERE session_id=?1",
            [sid],
            |row| row.get(0),
        )
        .optional()?
        .flatten())
}

fn belongs(conn: &Connection, sid: &str, preview: &str) -> Result<bool> {
    Ok(conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM previews WHERE id=?1 AND session_id=?2)
             OR EXISTS(SELECT 1 FROM source_branches WHERE forked_from_preview_id=?1 AND session_id=?2)",
        params![preview, sid], |row| row.get(0),
    )?)
}

fn head_conflict() -> Error {
    Error::new(
        409,
        "source_branch_head_conflict",
        "Use the current branch head, or explicitly fork from the archived preview",
    )
}

pub(crate) fn check_new_base(
    conn: &Connection,
    sid: &str,
    base: Option<&str>,
) -> Result<Option<String>> {
    if let Some(preview) = base
        && !belongs(conn, sid, preview)?
    {
        return Err(Error::reference(
            "The base preview must belong to the session or be its fork point",
        ));
    }
    let head = head(conn, sid)?;
    if head.is_some() && head.as_deref() != base {
        return Err(head_conflict());
    }
    Ok(head)
}

pub(crate) fn check_attempt_head(
    conn: &Connection,
    sid: &str,
    attempt: &str,
) -> Result<Option<String>> {
    let head = head(conn, sid)?;
    if let Some(head) = &head {
        let expected: Option<String> = conn
            .query_row(
                "SELECT expected_preview_id FROM source_branch_attempt_heads WHERE attempt_id=?1",
                [attempt],
                |row| row.get(0),
            )
            .optional()?;
        if expected.as_ref() != Some(head) {
            return Err(head_conflict());
        }
    }
    Ok(head)
}

pub(crate) fn bind_attempt(conn: &Connection, attempt: &str, head: &str) -> Result<()> {
    conn.execute(
        "INSERT INTO source_branch_attempt_heads(attempt_id,expected_preview_id) VALUES (?1,?2)
         ON CONFLICT(attempt_id) DO UPDATE SET expected_preview_id=excluded.expected_preview_id",
        params![attempt, head],
    )?;
    Ok(())
}

fn unrecorded() -> Error {
    Error::new(
        409,
        "fork_source_unrecorded",
        "The selected archive needs a verified source commit",
    )
}

impl Store {
    pub(crate) fn source_branch(&self, sid: &str) -> Result<Value> {
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        session(&tx, sid)?;
        sync_branch(self.root(), &tx, sid)?;
        let branch = read(&tx, sid)?
            .map(|branch| view(&tx, sid, branch))
            .transpose()?;
        tx.commit()?;
        Ok(json!({"branch": branch}))
    }

    pub(crate) fn fork_session(&self, sid: &str, input: ForkInput) -> Result<(bool, Value)> {
        if !Uuid::parse_str(&input.request_id).is_ok_and(|id| id.to_string() == input.request_id)
            || input.preview_id.is_some() == input.release_id.is_some()
        {
            return Err(Error::invalid(
                "Supply a canonical request UUID and exactly one preview_id or release_id",
            ));
        }
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let source = session(&tx, sid)?;
        let existing: Option<String> = tx
            .query_row(
                "SELECT session_id FROM source_branches WHERE request_id=?1",
                [&input.request_id],
                |row| row.get(0),
            )
            .optional()?;
        let (created, child) = if let Some(child) = existing {
            let branch =
                read(&tx, &child)?.ok_or_else(|| Error::internal("Missing fork branch"))?;
            if branch.origin_session.as_deref() != Some(sid)
                || branch.release != input.release_id
                || input
                    .preview_id
                    .as_ref()
                    .is_some_and(|id| branch.seed.as_ref() != Some(id))
            {
                return Err(Error::new(
                    409,
                    "fork_request_conflict",
                    "This request ID already identifies another fork",
                ));
            }
            (false, child)
        } else {
            let seed = if let Some(preview) = input.preview_id {
                preview
            } else {
                tx.query_row(
                    "SELECT preview_id FROM local_releases WHERE id=?1",
                    [input.release_id.as_deref().unwrap()],
                    |row| row.get::<_, String>(0),
                )
                .optional()?
                .ok_or_else(Error::missing)?
            };
            if !belongs(&tx, sid, &seed)? {
                return Err(Error::reference(
                    "The selected archive must belong to the source session",
                ));
            }
            verified_source(self.root(), &tx, &seed)?.ok_or_else(unrecorded)?;
            let repository = if let Some(branch) = read(&tx, sid)? {
                sync_branch(self.root(), &tx, sid)?;
                branch.repository
            } else {
                let current = source["current_preview_id"]
                    .as_str()
                    .ok_or_else(unrecorded)?;
                if current != seed {
                    verified_source(self.root(), &tx, current)?.ok_or_else(unrecorded)?;
                }
                let repository = source["model_uid"].as_str().unwrap().to_owned();
                tx.execute(
                    "INSERT INTO source_branches(session_id,repository_uid) VALUES (?1,?2)",
                    params![sid, repository],
                )?;
                tx.execute(
                    "INSERT INTO source_branch_attempt_heads(attempt_id,expected_preview_id)
                     SELECT a.id,p.id FROM sessions s JOIN attempts a ON a.id=s.current_attempt_id
                     JOIN previews p ON p.id=s.current_preview_id
                     WHERE s.id=?1 AND a.state='running' AND (a.base_preview_id=p.id OR p.attempt_id=a.id)",
                    [sid],
                )?;
                repository
            };
            let child = Uuid::new_v4().to_string();
            tx.execute(
                "INSERT INTO sessions(id,model_uid,current_preview_id) VALUES (?1,?2,?3)",
                params![child, Uuid::new_v4().to_string(), seed],
            )?;
            tx.execute(
                "INSERT INTO source_branches(session_id,repository_uid,request_id,
                 forked_from_session_id,forked_from_preview_id,forked_from_release_id)
                 VALUES (?1,?2,?3,?4,?5,?6)",
                params![
                    child,
                    repository,
                    input.request_id,
                    sid,
                    seed,
                    input.release_id
                ],
            )?;
            (true, child)
        };
        let branch = read(&tx, &child)?.ok_or_else(|| Error::internal("Missing fork branch"))?;
        let response =
            json!({"session": session(&tx, &child)?, "branch": view(&tx, &child, branch)?});
        tx.commit()?;
        sync_committed(self.root(), &mut conn, &[sid, &child]).map_err(|error| {
            eprintln!("CAD fork projection pending: {}", error.code);
            Error::new(
                503,
                "source_branch_pending",
                "Fork is recorded; retry with the same request ID to verify its Git ref",
            )
        })?;
        Ok((created, response))
    }
}
