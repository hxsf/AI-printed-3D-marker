//! The API owns names, commits, authorizations and progress. The project worker
//! only stages anonymous source bytes. The normal build_source path still
//! re-derives the exact files from the frozen goal before running any CAD.
use crate as marker;
use crate::{
    operation_trace::StageClock,
    source_edit::{BuildSource, MAX_SOURCE_BYTES, SourceEdit, SourceGoal},
    source_git::verified_tree,
    source_project::ManagedRoot,
    store::{Error, Result, Store, fence},
};
use serde_json::Value;
use std::{collections::BTreeMap, sync::Arc, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::UnixStream,
};

#[path = "bin/cad_agent/stage_wire.rs"]
mod wire;
use wire::Operation;

fn prepare(
    store: &Store,
    attempt: &Value,
    id: &str,
    revision: i64,
) -> Result<(Vec<String>, Vec<u8>)> {
    let db = store.connection()?;
    let row = fence(&db, id, revision, true)?;
    crate::step_import::reject_generic(&db, id)?;
    for field in ["session_id", "base_preview_id", "goal", "checkpoint"] {
        if row[field] != attempt[field] {
            return Err(Error::missing());
        }
    }
    let (names, operations): (Vec<_>, Vec<_>) = if let Some(root) = ManagedRoot::for_attempt(&row) {
        if !crate::provider::source::authorized(&db, id, &row) {
            return Err(Error::missing());
        }
        root.files()
            .into_iter()
            .map(|(name, text)| (name, Operation::Create { text }))
            .unzip()
    } else {
        let base = row["base_preview_id"].as_str().ok_or_else(Error::missing)?;
        let goal = row["goal"]
            .as_str()
            .and_then(SourceGoal::read)
            .ok_or_else(Error::missing)?;
        goal.validate()?;
        if goal.text.is_some() || goal.edits.is_empty() {
            return Err(Error::invalid("Missing accepted source patch"));
        }
        let (commit, mut tree) =
            verified_tree(store.root(), &db, base)?.ok_or_else(Error::missing)?;
        if commit != goal.source_commit_id {
            return Err(Error::invalid(
                "Source commit differs from the accepted base",
            ));
        }
        if let Some(parameter) = goal.parameter {
            let profile = crate::source_parameters::Profile::from_verified(commit, &tree.files)
                .ok_or_else(Error::missing)?;
            if profile.edit(parameter)?.edits != goal.edits {
                return Err(Error::invalid(
                    "Source parameter patch differs from its declaration",
                ));
            }
        } else if !crate::provider::source::authorized(&db, id, &row) {
            return Err(Error::missing());
        }
        let mut names = Vec::new();
        let mut operations = Vec::new();
        for edit in goal.edits {
            let name = edit.path().to_owned();
            let original = tree
                .files
                .remove(&format!("source/{name}"))
                .map(|bytes| {
                    if bytes.len() > MAX_SOURCE_BYTES {
                        return Err(Error::invalid("Source file exceeds stage budget"));
                    }
                    String::from_utf8(bytes).map_err(|_| Error::invalid("Invalid source encoding"))
                })
                .transpose()?;
            let operation = match (edit, original) {
                (SourceEdit::Create { text, .. }, None) => Operation::Create { text },
                (SourceEdit::Replace { before, after, .. }, Some(original)) => Operation::Replace {
                    original,
                    before,
                    after,
                },
                (SourceEdit::ReplaceMany { changes, .. }, Some(original)) => {
                    Operation::ReplaceMany { original, changes }
                }
                _ => {
                    return Err(Error::invalid(
                        "Source patch does not match the selected file",
                    ));
                }
            };
            names.push(name);
            operations.push(operation);
        }
        (names, operations)
    };
    let request = wire::encode(&operations)
        .ok_or_else(|| Error::invalid("Source stage request too large"))?;
    Ok((names, request))
}

fn failed() -> Error {
    Error::new(
        502,
        "project_stage_failed",
        "项目 Worker 未能完成源码准备。",
    )
}

pub(crate) async fn stage(
    store: Arc<Store>,
    attempt: &Value,
    mut stream: UnixStream,
) -> Result<BuildSource> {
    let id = attempt["id"]
        .as_str()
        .ok_or_else(Error::missing)?
        .to_owned();
    let revision = attempt["input_revision"]
        .as_i64()
        .ok_or_else(Error::missing)?;
    let root = attempt["base_preview_id"].is_null();
    let frozen = attempt.clone();
    let aid = id.clone();
    let (names, request) =
        crate::api::run(store.clone(), move |s| prepare(s, &frozen, &aid, revision)).await?;
    let clock = StageClock::start();
    let mut reply = Vec::new();
    // LF closes the child's input via the manager. Half-closing our socket
    // would signal cancellation. EOF also covers the manager's exit verdict.
    tokio::time::timeout(Duration::from_secs(30), async {
        stream.write_all(&request).await?;
        stream
            .take((wire::MAX_FRAME + 1) as u64)
            .read_to_end(&mut reply)
            .await
    })
    .await
    .map_err(|_| failed())?
    .map_err(|_| failed())?;
    let outputs = wire::decode::<String>(&reply).ok_or_else(failed)?;
    if outputs.len() != names.len()
        || outputs.iter().map(String::len).sum::<usize>() > MAX_SOURCE_BYTES
    {
        return Err(failed());
    }
    let files: BTreeMap<_, _> = names.into_iter().zip(outputs).collect();
    crate::api::run(store, move |s| {
        let mut db = s.connection()?;
        let tx = db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        fence(&tx, &id, revision, true)?;
        if root {
            for (name, content) in &files {
                let event = wire::created(revision, name, content, &clock);
                s.append_event_in(&tx, &id, serde_json::from_value(event)?)?;
            }
        }
        let (event, call_id) = wire::starting(revision, root);
        s.append_event_in(&tx, &id, serde_json::from_value(event)?)?;
        tx.commit()?;
        Ok(BuildSource {
            input_revision: revision,
            files,
            tool_call_id: Some(call_id),
        })
    })
    .await
}
