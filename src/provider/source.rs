//! Managed planning submits one root file or one atomic patch from bounded reads.
//! Only the existing mount-free CAD runner executes project source.
use super::{RESTART, Selection, live::Turn, transport, transport_message};
use crate::{
    cad_review::CadWorker,
    project_dialogue::ProjectDialogue,
    snapshot::hash,
    source_edit::{
        MAX_REPLACEMENTS, Picks, Replacement, SourceEdit, SourceGoal, SourceObservation,
        read_excerpt, validate_source_path,
    },
    source_git::verified_tree,
    source_project::{ManagedRoot, NATIVE_VERSION, SourceEngine},
    store::{self, Error, Result, Store},
};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{collections::BTreeMap, sync::Arc};

mod dialogue;
mod harness;
pub use harness::worker_main;
use harness::{Host, Request, Worker};
mod measurement;
mod repair;
mod review;
use repair::RepairGrant;
pub(crate) use repair::{DraftError, RepairDecision, repair_failed};
pub(crate) use review::{Decision, ReviewGrant, Subject};

#[derive(Deserialize)]
#[serde(untagged, deny_unknown_fields)]
enum Wire {
    Call { tool: String, arguments: String },
    Reply { reply: String },
}

const INVALID: &str = "模型没有给出可核对的工具操作";
const UNSUPPORTED: &str = "请打开有可读 model.py 和已归档几何的受管源码版本";
// Sliding context only. Evicting an old measurement never ends an attempt.
const RECENT_MEASUREMENTS: usize = 8;

// Even a valid direct patch is not an authorization to enable the managed
// runner. A submission accepted with this exact frozen target is required.
pub(crate) fn authorized(db: &Connection, id: &str, row: &Value) -> bool {
    if let Some(dialogue) = row["goal"].as_str().and_then(ProjectDialogue::read) {
        return row["base_preview_id"].is_null()
            && db
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM conversation_source_inputs i
             JOIN conversation_messages m ON m.id=i.message_id
             WHERE i.attempt_id=?1 AND m.session_id=?2 AND m.id=?3
               AND (json_extract(i.outcome,'$.decision')='provider_source' OR
                    (json_extract(i.outcome,'$.decision')='freecad_file' AND ?5='freecad'
                     AND EXISTS(SELECT 1 FROM conversation_files f
                       WHERE f.session_id=m.session_id AND f.submission_id=m.submission_id
                         AND lower(substr(f.display_name,-3))='.py' AND f.content=CAST(?6 AS BLOB))))
               AND json_extract(i.outcome,'$.attempt_id')=?1
               AND json_type(i.context,'$.base_preview_id')='null'
               AND json_type(i.context,'$.source_commit_id')='null'
               AND json_extract(i.context,'$.expected_input_revision')+1=?4
               AND NOT EXISTS(SELECT 1 FROM previews WHERE session_id=?2))",
                    params![
                        id,
                        row["session_id"].as_str(),
                        dialogue.message_id,
                        row["input_revision"].as_i64(),
                        row["checkpoint"]["engine"].as_str(),
                        row["checkpoint"]["model_py"].as_str()
                    ],
                    |r| r.get(0),
                )
                .unwrap_or(false);
    }
    let Some(goal) = row["goal"].as_str().and_then(SourceGoal::read) else {
        return false;
    };
    db.query_row(
        "SELECT EXISTS(SELECT 1 FROM conversation_source_inputs i
         JOIN conversation_messages m ON m.id=i.message_id
         JOIN previews p ON p.id=?3 AND p.session_id=m.session_id
         JOIN preview_source_commits c ON c.preview_id=p.id
         WHERE i.attempt_id=?1 AND m.session_id=?2 AND c.commit_id=?4
           AND json_extract(i.outcome,'$.decision')='provider_source'
           AND json_extract(i.outcome,'$.attempt_id')=?1
           AND json_extract(i.context,'$.base_preview_id')=?3
           AND json_extract(i.context,'$.source_commit_id')=?4
           AND json_extract(i.context,'$.expected_input_revision')+1=?5)",
        params![
            id,
            row["session_id"].as_str(),
            row["base_preview_id"].as_str(),
            goal.source_commit_id,
            row["input_revision"].as_i64()
        ],
        |r| r.get(0),
    )
    .unwrap_or(false)
}

#[derive(Serialize, Deserialize)]
struct Project {
    files: BTreeMap<String, String>,
    native_parameters: Option<Value>,
    picks: Picks,
    correction: Option<Value>,
    revision: i64,
    identity: Value,
}

impl Project {
    // Bind observed lengths to the selected commit. Only include native
    // objects actually named in the requested window, never the whole file.
    fn add_lengths(&self, read: &mut Value, lines: &str) {
        let Some(values) = self.native_parameters.as_ref().and_then(Value::as_object) else {
            return;
        };
        let lengths: BTreeMap<_, _> = values
            .iter()
            .filter(|(key, value)| {
                let Some((object, _)) = key.split_once('.') else {
                    return false;
                };
                key.len() <= 96
                    && value.is_number()
                    && (lines.contains(&format!(r#""{object}""#))
                        || lines.contains(&format!("'{object}'")))
            })
            .take(12)
            .collect();
        if !lengths.is_empty() {
            read["lengths_mm"] = json!(lengths);
        }
    }
}

mod original;

// One explicit sibling redo. Bind the reference candidate back to the exact
// accepted edit, never a user's most recent message or the latest preview.
pub(crate) fn correction(
    db: &Connection,
    sid: &str,
    candidate: &str,
    base: &str,
    commit: &str,
) -> Result<Value> {
    let stale = || {
        Error::new(
            409,
            "source_correction_stale",
            "请从原修改消息重新选择要纠正的版本。",
        )
    };
    let (attempt, revision, event, prior, result, identity): (String, i64, Value, Value, Value, Value) = db.query_row(
        "SELECT a.id,c.input_revision,e.payload,p.parameters,c.parameters,b.cad_identity
         FROM previews c
         JOIN previews p ON p.id=c.base_preview_id AND p.session_id=c.session_id
         JOIN attempts a ON a.id=c.attempt_id AND a.session_id=c.session_id
         JOIN preview_source_commits g ON g.preview_id=p.id
         JOIN preview_source_commits child ON child.preview_id=c.id
         JOIN preview_snapshots s ON s.preview_id=c.id
         JOIN preview_snapshots b ON b.preview_id=p.id
         JOIN events e ON e.attempt_id=a.id AND e.preview_id=c.id AND e.kind='preview'
         WHERE c.id=?1 AND c.session_id=?2 AND p.id=?3 AND g.commit_id=?4
            AND a.state='completed' AND a.base_preview_id=p.id AND a.input_revision=c.input_revision
            AND e.session_id=c.session_id
            AND json_extract(s.cad_identity,'$.version')=?5 AND json_extract(b.cad_identity,'$.version')=?5",
        params![candidate,sid,base,commit,NATIVE_VERSION],
        |r| Ok((r.get(0)?, r.get(1)?, store::parse(r.get(2)?)?,store::parse(r.get(3)?)?,
            store::parse(r.get(4)?)?,store::parse(r.get(5)?)?)),
    ).optional()?.ok_or_else(stale)?;
    let (mut previous, tags) = original::request(db, sid, &attempt, base, commit, revision)?;
    let edit = &event["source_edit"];
    if edit["base_preview_id"] == base {
        for key in [
            "target_part",
            "target_pick",
            "model_intent",
            "added_mm3",
            "removed_mm3",
        ] {
            if !edit[key].is_null() {
                previous[key] = edit[key].clone();
            }
        }
    }
    // Resolve previous picks against the parent only. These summaries cannot
    // grant edit rights or become current inspect_pick numbers.
    if !tags.is_empty() {
        let (_, index, manifest) =
            crate::source_edit::verified_geometry(db, base, &identity).map_err(|_| stale())?;
        let picks = Picks::resolve(base, &index, &manifest, tags.iter()).map_err(|_| stale())?;
        previous["picks"] = json!(
            picks
                .items
                .into_iter()
                .map(|item| item.summary)
                .collect::<Vec<_>>()
        );
    }
    let changes: BTreeMap<_, _> = result
        .as_object()
        .ok_or_else(stale)?
        .iter()
        .filter(|(name, after)| {
            name.len() <= 96
                && after.is_number()
                && prior[*name].is_number()
                && prior[*name] != **after
        })
        .take(6)
        .map(|(key, value)| (key, json!({"from":prior[key],"to":value})))
        .collect();
    if !changes.is_empty() {
        previous["changes_mm"] = json!(changes);
    }
    Ok(previous)
}

fn project(store: &Store, row: &Value, goal: &SourceGoal) -> Result<Project> {
    let db = store.connection()?;
    let id = row["id"].as_str().ok_or_else(Error::missing)?;
    let base = row["base_preview_id"].as_str().ok_or_else(Error::missing)?;
    if !authorized(&db, id, row) || goal.text.is_none() {
        return Err(Error::missing());
    }
    let message = goal.message.as_ref().ok_or_else(Error::missing)?;
    let (identity, revision, redo, frozen): (Value, i64, Option<String>, Value) = db.query_row(
        "SELECT s.cad_identity,p.input_revision,json_extract(i.context,'$.correction_of'),m.attachments
         FROM preview_snapshots s JOIN previews p ON p.id=s.preview_id
         JOIN conversation_source_inputs i ON i.attempt_id=?2
         JOIN conversation_messages m ON m.id=i.message_id AND m.session_id=p.session_id
         WHERE p.id=?1 AND i.message_id=?3",
        params![base, id, message.message_id],
        |r| Ok((store::parse(r.get(0)?)?, r.get(1)?, r.get(2)?,store::parse(r.get(3)?)?)),
    )?;
    let (commit, tree) = verified_tree(store.root(), &db, base)?.ok_or_else(Error::missing)?;
    if commit != goal.source_commit_id {
        return Err(Error::missing());
    }
    let picks = Picks::for_message(
        &db,
        base,
        &identity,
        &commit,
        &message.attachments,
        frozen.as_array().ok_or_else(Error::missing)?,
    )?;
    let correction = redo
        .map(|candidate| {
            correction(
                &db,
                row["session_id"].as_str().ok_or_else(Error::missing)?,
                &candidate,
                base,
                &commit,
            )
        })
        .transpose()?;
    let native_parameters = if identity["version"] == NATIVE_VERSION {
        let params: Value = serde_json::from_slice(
            tree.files
                .get("parameters.json")
                .ok_or_else(Error::missing)?,
        )?;
        if params["units"] != "mm" {
            return Err(Error::missing());
        }
        Some(params)
    } else {
        None
    };
    let mut files = BTreeMap::new();
    for (name, bytes) in tree.files {
        let Some(path) = name.strip_prefix("source/") else {
            continue;
        };
        if !path.ends_with(".py") {
            continue;
        }
        validate_source_path(path)?;
        files.insert(
            path.to_owned(),
            String::from_utf8(bytes).map_err(|_| Error::missing())?,
        );
    }
    if !files.contains_key("model.py")
        || files.len() > 100
        || files.values().map(String::len).sum::<usize>() > crate::source_edit::MAX_SOURCE_BYTES
    {
        return Err(Error::missing());
    }
    Ok(Project {
        files,
        native_parameters,
        picks,
        correction,
        revision,
        identity,
    })
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Read {
    path: Option<String>,
    first_line: usize,
    last_line: usize,
    #[serde(default)]
    find: String,
}

// A long native file still costs at most one small window per read. Locate
// literals locally on the already verified Git bytes. Never interpret a regex,
// send an index of the project or expose a partial UTF-8 line for patching.
fn native_window(
    file: &str,
    first: usize,
    last: usize,
    find: &str,
) -> std::result::Result<Option<(usize, usize, String)>, &'static str> {
    if first == 0
        || last < first
        || find.len() > 96
        || find.contains(['\r', '\n'])
        || (find.is_empty() && last - first >= 64)
    {
        return Err(INVALID);
    }
    // Retain CRLF verbatim inside a multi-line replacement.
    let rows: Vec<_> = file.split_terminator('\n').collect();
    let end = last.min(rows.len());
    let start = first - 1;
    if start >= end {
        return Ok(None);
    }
    let Some(offset) = rows[start..end].iter().position(|line| line.contains(find)) else {
        return Ok(None);
    };
    let hit = start + offset;
    let mut from = hit;
    let mut to = hit + 1;
    let mut remaining = 4096usize.checked_sub(rows[hit].len()).ok_or(INVALID)?;
    if !find.is_empty() {
        while from > start && hit - from < 4 && rows[from - 1].len() < remaining {
            from -= 1;
            remaining -= rows[from].len() + 1;
        }
    }
    let stop = if find.is_empty() {
        end
    } else {
        end.min(hit + 9)
    };
    while to < stop && rows[to].len() < remaining {
        remaining -= rows[to].len() + 1;
        to += 1;
    }
    Ok(Some((from + 1, to, rows[from..to].join("\n"))))
}

// Serialize the tool fields from the same type that decodes the call.
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Inspect<T = usize> {
    pick: T,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct InspectPart {
    part: usize,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct EditPatch {
    changes: Vec<Replacement>,
    target_pick: Option<usize>,
    #[serde(default)]
    intent: String,
}

// The model can quote only bytes currently visible from this one frozen file.
// Never concatenate disjoint excerpts into a fictitious source fragment.
fn checked_patch(
    input: &Value,
    files: &BTreeMap<String, String>,
    mut changes: Vec<Replacement>,
) -> Option<SourceEdit> {
    let path = input["read"]["path"].as_str()?;
    if !(1..=MAX_REPLACEMENTS).contains(&changes.len())
        || changes.iter().any(|change| {
            !["read", "earlier_read"].iter().any(|&key| {
                input[key]["path"] == path
                    && input[key]["lines"]
                        .as_str()
                        .is_some_and(|lines| lines.contains(&change.before))
            })
        })
    {
        return None;
    }
    let edit = if changes.len() == 1 {
        let Replacement { before, after } = changes.pop()?;
        SourceEdit::Replace {
            path: path.into(),
            before,
            after,
        }
    } else {
        SourceEdit::ReplaceMany {
            path: path.into(),
            changes,
        }
    };
    crate::source_edit::validate_edit(&edit).ok()?;
    edit.apply(Some(files.get(path)?)).ok()?;
    Some(edit)
}

#[derive(Serialize, Deserialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
enum Outcome {
    BoxCopy(Value),
    Reply(String),
    Build {
        edit: SourceEdit,
        target_pick: Option<usize>,
        intent: Option<String>,
    },
    Create(ManagedRoot),
    Ask(String, Value),
}

fn progress(db: &Connection, row: &Value, message: &str, tool: SourceObservation) -> Result<()> {
    store::event(
        db,
        row["session_id"].as_str().unwrap(),
        row["id"].as_str().unwrap(),
        None,
        "progress",
        json!({"input_revision":row["input_revision"],"message":message,"source_tool":tool}),
    )?;
    Ok(())
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Create {
    engine: SourceEngine,
    model_py: String,
}

// An invalid typed call describes no side effect. Feed the current contract
// back to the model without changing turns, grants or the selected version.
fn bad_arguments(tool: &str, retry: &str) -> Value {
    json!({"tool":tool,"ok":false,"code":"invalid_arguments","retry":retry})
}

fn create_project(arguments: &str) -> std::result::Result<ManagedRoot, Value> {
    let Create { engine, model_py } = serde_json::from_str(arguments).map_err(|_| {
        bad_arguments(
            "create_and_build",
            "Use engine freecad or cadquery and model_py as a string.",
        )
    })?;
    ManagedRoot::new(engine, model_py).ok_or_else(|| {
        bad_arguments(
            "create_and_build",
            "Supply one complete, nonempty model_py without NUL, up to 64 KiB UTF-8.",
        )
    })
}

// Observation is shared by editable source and frozen data. Never grant a
// data-only import the source-program authorization used by the runner.
fn may_observe(db: &Connection, id: &str, row: &Value) -> bool {
    if row["goal"] == crate::fcstd::GOAL {
        crate::fcstd::Target::bound(db, row).is_ok()
    } else {
        authorized(db, id, row)
    }
}

#[derive(Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Task {
    Create,
    Source,
    Imported,
    Review,
    Repair {
        // Private Worker field. Only line hints travel to the provider.
        writable: Option<Vec<std::ops::Range<usize>>>,
    },
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Work {
    task: Task,
    project: Option<Project>,
    input: Value,
}

fn prepare(
    store: &Store,
    row: &Value,
    selected: &Selection,
    can_query: bool,
) -> std::result::Result<(Work, super::Question), &'static str> {
    if row["base_preview_id"].is_null() {
        let mut input = json!({});
        let binding = dialogue::open(store, row, selected, &mut input)?;
        return Ok((
            Work {
                task: Task::Create,
                project: None,
                input,
            },
            binding,
        ));
    }
    let (access, project, mut input) = if row["goal"] == crate::fcstd::GOAL {
        let db = store.connection().map_err(|_| RESTART)?;
        let (target, text, picks) = crate::fcstd::Target::bound(&db, row).map_err(|_| RESTART)?;
        let mut input = json!({"text":text, "imported":true});
        if let Some(selected) = target.selected_box() {
            input["selected_box"] = selected;
        }
        let project = Project {
            files: BTreeMap::new(),
            native_parameters: None,
            picks,
            correction: None,
            revision: target.revision,
            identity: target.identity.clone(),
        };
        (Task::Imported, project, input)
    } else {
        let mut goal = row["goal"]
            .as_str()
            .and_then(SourceGoal::read)
            .ok_or(RESTART)?;
        let project = project(store, row, &goal).map_err(|err| match err.code {
            "source_pick" => "标注和当前版本无法对应，请回到原版重新勾选。",
            _ => UNSUPPORTED,
        })?;
        let input = json!({"text":goal.text.take().ok_or(RESTART)?,
            "files":project.files.keys().collect::<Vec<_>>()});
        (Task::Source, project, input)
    };
    let files = &project.files;
    let freecad = project.native_parameters.is_some();
    let picks = &project.picks;
    input["revision"] = json!(project.revision);
    input["units"] = json!("mm");
    if let Some(previous) = &project.correction {
        input["redo"] = previous.clone();
    }
    if freecad {
        input["model_lines"] = json!(files["model.py"].lines().count());
    }
    if !picks.items.is_empty() {
        input["picks"] = json!(picks.items.iter().map(|p| &p.summary).collect::<Vec<_>>());
        input["_inspect_fields"] = json!(Inspect {
            pick: json!({"type":"integer","minimum":1,"maximum":picks.items.len()})
        });
    }
    if matches!(access, Task::Source) {
        input["_change_limit"] = json!(MAX_REPLACEMENTS);
        if picks.multipart() {
            input["multipart"] = json!(true);
        }
        if picks.owners.is_empty() && picks.multipart() {
            input["edit_blocked"] = json!("Select a part, face, edge or loop to edit.");
        }
        if picks.owners.len() > 1 {
            input["choose_target"] = json!(true);
        }
    }
    if can_query && picks.multipart() {
        input["can_measure"] = json!(true);
    }
    let turn = dialogue::open(store, row, selected, &mut input)?;
    // A question can have been asked on a transient first draft. Once saved,
    // the inventory describes an archived model with its normal edit scope.
    if input.get("model").is_some() {
        input["model"] = picks.inspect_model(project.revision);
        if can_query && picks.part_names().len() > 2 {
            input["can_measure"] = json!(true);
        }
    }
    let elements = measurement::eligible_elements(picks);
    if can_query && elements.len() >= 2 && !(elements.len() == 2 && input["gaps"].is_array()) {
        input["gap_picks"] = json!(elements);
    }
    Ok((
        Work {
            task: access,
            project: Some(project),
            input,
        },
        turn,
    ))
}

async fn propose(worker: &Worker<'_>, work: &Work) -> std::result::Result<Outcome, &'static str> {
    let mut input = work.input.clone();
    let root = matches!(work.task, Task::Create);
    let source = work.project.as_ref();
    let freecad = source.is_some_and(|p| p.native_parameters.is_some());
    if let Some(project) = source {
        dialogue::restore_reads(project, &mut input)?;
    }
    let reviewing = matches!(work.task, Task::Review | Task::Repair { .. });
    // All phases share the same dialogue. Only a completed call of an
    // offered tool gets feedback. Transport and authority checks still fail closed.
    loop {
        let wire = worker.request(&input, root, freecad).await?;
        input.as_object_mut().unwrap().remove("error");
        // Help belongs to the decision that requested it, never the archive.
        input.as_object_mut().unwrap().remove("freecad_support");
        let (tool, arguments) = match wire {
            Wire::Reply { reply } if !reply.trim().is_empty() => return Ok(Outcome::Reply(reply)),
            Wire::Reply { .. } => return Err(INVALID),
            Wire::Call { tool, arguments } => (tool, arguments),
        };
        input["last_tool"] = json!(tool);
        if tool == "inspect_freecad" && (root || freecad) {
            if serde_json::from_str::<Value>(&arguments).ok() == Some(json!({})) {
                worker.publish("running", "", Some(&tool))?;
                input["freecad_support"] =
                    json!({"tool":tool,"ok":true,"data":&*repair::NATIVE_SUPPORT});
            } else {
                input["error"] =
                    bad_arguments(&tool, "Use {}. No model, file or version is needed.");
            }
            continue;
        }
        if tool == "ask" {
            match dialogue::pause(&arguments, &input) {
                Err(INVALID) => {
                    input["error"] =
                        bad_arguments(&tool, "Provide a nonempty question string up to 32 KiB.");
                    continue;
                }
                result => return result,
            }
        }
        if root {
            if tool != "create_and_build" {
                return Err(INVALID);
            }
            match create_project(&arguments) {
                Ok(project) => return Ok(Outcome::Create(project)),
                Err(issue) => {
                    input["error"] = issue;
                    continue;
                }
            }
        }
        let project = source.ok_or(INVALID)?;
        let files = &project.files;
        let picks = &project.picks;
        let elements = measurement::eligible_elements(picks);
        match tool.as_str() {
            "check_interference" if input["can_measure"] == true => {
                // Model numbers refer to this archived inventory or this draft.
                // Before inspect_model, only explicitly marked parts are known.
                let inventory = input["model"].is_object();
                let pair = if inventory {
                    review::pair(picks.part_names(), &arguments)
                } else {
                    measurement::owners(picks, &arguments)
                };
                let Some(parts) = pair else {
                    let retry = if inventory {
                        "Use first_part and second_part from model.parts, or {} for two parts."
                    } else if picks.owners.len() == 2 {
                        "Both parts are bound. Use {}."
                    } else {
                        "Choose first_pick and second_pick on different parts."
                    };
                    input["error"] =
                        json!({"tool":tool,"ok":false,"code":"invalid_pair","retry":retry});
                    continue;
                };
                let already = |m: &Value| {
                    m["parts"] == json!(parts) || m["parts"] == json!([parts[1], parts[0]])
                };
                if already(&input["measurement"])
                    || input["earlier_measurements"]
                        .as_array()
                        .is_some_and(|v| v.iter().any(already))
                {
                    input["error"] = json!({"tool":tool,"ok":false,"code":"already_measured","retry":"Use the existing result for this pair."});
                    continue;
                }
                worker.publish("running", "", Some(&tool))?;
                let receipt = worker.call(Request::Interference(parts)).await?;
                if receipt["ok"] == false {
                    input["error"] = receipt;
                    continue;
                }
                if picks.part_names().len() == 2 {
                    input.as_object_mut().unwrap().remove("can_measure");
                }
                if input["measurement"].is_object() {
                    let previous = input["measurement"].take();
                    let history = input
                        .as_object_mut()
                        .unwrap()
                        .entry("earlier_measurements")
                        .or_insert_with(|| json!([]))
                        .as_array_mut()
                        .ok_or(RESTART)?;
                    history.push(previous);
                    if history.len() > RECENT_MEASUREMENTS {
                        history.remove(0);
                    }
                }
                input["measurement"] = receipt;
            }
            "measure_gap" if input.get("gap_picks").is_some() => {
                let Some(pair) = measurement::pair(&elements, &arguments) else {
                    let retry = if elements.len() == 2 {
                        "Both elements are bound. Use {}."
                    } else {
                        "Use two different numbers from gap_picks."
                    };
                    input["error"] =
                        json!({"tool":tool,"ok":false,"code":"invalid_pair","retry":retry});
                    continue;
                };
                if input["gaps"].as_array().is_some_and(|gaps| {
                    gaps.iter().any(|data| {
                        data["picks"] == json!(pair) || data["picks"] == json!([pair[1], pair[0]])
                    })
                }) {
                    input["error"] = json!({"tool":tool,"ok":false,"code":"already_measured","retry":"Use the existing result in gaps."});
                    continue;
                }
                worker.publish("running", "", Some(&tool))?;
                let receipt = worker.call(Request::Gap(pair)).await?;
                if receipt["ok"] == false {
                    input["error"] = receipt;
                    continue;
                }
                if elements.len() == 2 {
                    input.as_object_mut().unwrap().remove("gap_picks");
                }
                let gaps = input
                    .as_object_mut()
                    .unwrap()
                    .entry("gaps")
                    .or_insert_with(|| json!([]))
                    .as_array_mut()
                    .ok_or(RESTART)?;
                gaps.push(receipt);
                if gaps.len() > RECENT_MEASUREMENTS {
                    gaps.remove(0);
                }
            }
            "inspect_model" if input.get("revision").is_some() => {
                if serde_json::from_str::<Value>(&arguments).ok() != Some(json!({})) {
                    input["error"] = json!({"tool":tool,"ok":false,"code":"invalid_arguments",
                        "retry":"The revision is bound. Use {}."});
                    continue;
                }
                worker.publish("running", "", Some(&tool))?;
                input["model"] = worker.call(Request::InspectModel).await?;
            }
            "inspect_part" if input["model"].is_object() => {
                let Some(InspectPart { part }) = serde_json::from_str::<InspectPart>(&arguments)
                    .ok()
                    .filter(|arg| (1..=picks.part_names().len()).contains(&arg.part))
                else {
                    input["error"] = json!({"tool":tool,"ok":false,"code":"unknown_part",
                        "retry":"Use a part number from model.parts, not a pick number."});
                    continue;
                };
                worker.publish("running", "", Some(&tool))?;
                input["parts"][part.to_string()] = worker.call(Request::InspectPart(part)).await?;
            }
            "inspect_pick" if !picks.items.is_empty() => {
                let Ok(Inspect { pick }) = serde_json::from_str::<Inspect>(&arguments) else {
                    input["error"] = json!({"tool":tool,"ok":false,"code":"invalid_pick","retry":"Pass one integer pick number."});
                    continue;
                };
                if picks.get(pick).is_none() {
                    input["error"] = json!({"tool":tool,"ok":false,"code":"unknown_pick","retry":"Use a number in picks."});
                    continue;
                };
                worker.publish("running", "", Some(&tool))?;
                input["geometry"][pick.to_string()] = worker.call(Request::Inspect(pick)).await?;
            }
            "set_box_dimension" => {
                if !matches!(work.task, Task::Imported | Task::Review)
                    || !input["selected_box"].is_object()
                {
                    return Err(INVALID);
                }
                match crate::fcstd::Change::proposal(&arguments, &input) {
                    Ok(change) => return Ok(Outcome::BoxCopy(change)),
                    Err(reason) => {
                        input["error"] = bad_arguments(&tool, reason);
                        continue;
                    }
                }
            }
            "read_source" if !files.is_empty() => {
                let Ok(Read {
                    path,
                    first_line,
                    last_line,
                    find,
                }) = serde_json::from_str::<Read>(&arguments)
                else {
                    input["error"] = json!({"tool":tool,"ok":false,"code":"invalid_arguments",
                        "retry":"Use integer first_line and last_line, and only fields in the tool definition."});
                    continue;
                };
                let path = path.or_else(|| (files.len() == 1).then(|| "model.py".into()));
                let Some((path, file)) = path.and_then(|path| files.get_key_value(&path)) else {
                    input["error"] = json!({"tool":tool,"ok":false,"code":"unknown_file",
                        "retry":"Read a path from files. Omit path if there is just one file."});
                    continue;
                };
                worker.publish("running", "", Some(&tool))?;
                let window = if freecad && path == "model.py" {
                    native_window(file, first_line, last_line, &find)
                } else if find.is_empty() {
                    read_excerpt(file, first_line, last_line)
                        .map(|(lines, end)| Some((first_line, end, lines)))
                        .map_err(|_| INVALID)
                } else {
                    Err(INVALID)
                };
                let Ok(Some((first_line, end, lines))) = window else {
                    // A miss supplies no new bytes. Previously verified windows
                    // remain valid on this exact draft until it changes.
                    input["error"] = if window.is_err() {
                        json!({"tool":tool,"ok":false,"code":"invalid_range","retry":"Use a shorter range of 1–64 lines or a shorter search."})
                    } else {
                        json!({"tool":tool,"ok":false,"code":"not_found","retry":"Change the literal or line range."})
                    };
                    continue;
                };
                worker
                    .call(Request::Read {
                        path: path.clone(),
                        first_line,
                        last_line: end,
                    })
                    .await?;
                dialogue::remember_read(project, &mut input, path, first_line, end, &lines);
            }
            "patch_and_build" => {
                let Ok(EditPatch {
                    changes,
                    target_pick,
                    intent,
                }) = serde_json::from_str::<EditPatch>(&arguments)
                else {
                    input["error"] = json!({"tool":tool,"ok":false,"code":"invalid_arguments",
                        "retry":"Use the listed fields and a changes array of exact before and after strings."});
                    continue;
                };
                // A draft has no live parent picks. Its authorized scope stays
                // on the server, including the exact target of a part edit.
                if (reviewing && target_pick.is_some())
                    || (!reviewing && picks.target(target_pick).is_err())
                {
                    input["error"] = json!({"tool":tool,"ok":false,"code":"unknown_target",
                        "retry":"Use a pick on the requested part, or clarify the target."});
                    continue;
                }
                let Some(edit) = checked_patch(&input, files, changes) else {
                    input["error"] = json!({"tool":tool,"ok":false,"code":"patch_conflict",
                        "retry":"Quote unique non-overlapping fragments from the visible reads. All changes use the original file."});
                    continue;
                };
                if let Task::Repair {
                    writable: Some(spans),
                } = &work.task
                    && edit.corrected_ranges(&files[edit.path()], spans).is_err()
                {
                    input["error"] = json!({"tool":tool,"ok":false,"code":"outside_edit",
                        "retry":"Change only text introduced by the failed patch. Preserve all surrounding context or explain the conflict."});
                    continue;
                }
                if !matches!(work.task, Task::Source | Task::Review | Task::Repair { .. }) {
                    return Err(INVALID);
                }
                let intent = intent.trim();
                let intent = (freecad
                    && !intent.is_empty()
                    && intent.chars().count() <= 160
                    && !intent.chars().any(char::is_control))
                .then(|| intent.to_owned());
                return Ok(Outcome::Build {
                    edit,
                    target_pick,
                    intent,
                });
            }
            _ => return Err(INVALID),
        }
    }
}

pub(crate) struct Planned {
    pub job: Value,
    // This permission stays in the API. No file import, replay or restarted
    // coordinator can recreate it from a saved goal.
    pub review: Option<ReviewGrant>,
}

// Resolve the provisional text attempt once. The original message and parent
// stay in SQLite. No provider selection or source excerpt is a Worker secret.
pub(crate) async fn plan(
    store: Arc<Store>,
    row: &Value,
    selected: Selection,
    cad: Option<Arc<CadWorker>>,
    scope: Option<&crate::project_runtime::Scope>,
) -> Result<Option<Planned>> {
    let id = row["id"].as_str().ok_or_else(Error::missing)?;
    let sid = row["session_id"].as_str().ok_or_else(Error::missing)?;
    let rev = row["input_revision"].as_i64().ok_or_else(Error::missing)?;
    let root = row["base_preview_id"].is_null();
    let live = Turn::begin(&store, id, rev)?;
    if root && (!authorized(&*store.connection()?, id, row) || !row["checkpoint"].is_null()) {
        return Err(Error::missing());
    }
    let mut binding = None;
    let mut may_repair = false;
    let mut review = None;
    let result = match prepare(&store, row, &selected, cad.is_some()) {
        Ok((work, question)) => {
            let host = Host {
                store: &store,
                row,
                selected: &selected,
                live: &live,
                cad: cad.as_deref(),
                candidate: None,
                work: &work,
                inspections: Default::default(),
                measurements: Default::default(),
                permitted: Default::default(),
            };
            let result = host.execute(scope).await;
            if matches!(
                result,
                Ok(Outcome::Build { .. } | Outcome::Create(_) | Outcome::BoxCopy(_))
            ) {
                review = Some(ReviewGrant::start(
                    selected.clone(),
                    question.clone(),
                    &work.input,
                    host.observations(),
                    host.measurements.into_inner().unwrap(),
                ));
            }
            binding = Some(question);
            may_repair = root
                || work
                    .project
                    .as_ref()
                    .is_some_and(|p| p.native_parameters.is_some());
            result
        }
        Err(reason) => Err(reason.to_string()),
    };
    let mut db = store.connection()?;
    let tx = db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
    let frozen = store::fence(&tx, id, rev, true)?;
    if frozen["goal"] != row["goal"] || !may_observe(&tx, id, &frozen) {
        return Err(Error::missing());
    }
    let state = selected.config.lock().unwrap();
    let result = if state
        .as_ref()
        .is_some_and(|c| c.version == selected.version)
    {
        result
    } else {
        Err(RESTART.to_string())
    };
    let next = match result {
        Ok(Outcome::BoxCopy(change)) => {
            let (parent, ..) = crate::fcstd::Target::bound(&tx, &frozen)?;
            let edit = parent
                .edit(serde_json::from_value(change)?)
                .ok_or_else(|| Error::invalid("请核对所选工件的旧尺寸和目标值。"))?;
            // Only this supervised invocation can pass the proposal to the runner.
            // It is not a checkpoint accepted from an agent or HTTP client.
            let mut job = frozen;
            job["box_edit"] = edit;
            Some(job)
        }
        Ok(Outcome::Ask(question, resume)) => {
            let binding = binding.ok_or_else(Error::missing)?;
            let checkpoint = json!({
                "schema":crate::contract::CLARIFICATION_SCHEMA, "question":question,
                "message_id":binding.message_id, "provider_tool":"ask",
                "need":crate::contract::ClarificationNeed::SourceQuestion,
            });
            crate::message_source::pause_for_answer(&tx, &frozen, checkpoint)?;
            state
                .as_ref()
                .ok_or_else(Error::missing)?
                .suspend(&tx, &binding, resume)?;
            None
        }
        Ok(Outcome::Create(project)) => {
            if !root {
                return Err(Error::missing());
            }
            let project =
                ManagedRoot::read(&serde_json::to_value(&project)?).ok_or_else(Error::missing)?;
            project.freeze(&tx, id)?;
            let job = store::attempt(&tx, id)?;
            if may_repair && job["checkpoint"]["engine"] == "freecad" {
                review.as_mut().ok_or_else(Error::missing)?.repair = Some(RepairGrant::root());
            }
            Some(job)
        }
        Ok(Outcome::Build {
            edit,
            target_pick,
            intent,
        }) => {
            let mut goal = row["goal"]
                .as_str()
                .and_then(SourceGoal::read)
                .ok_or_else(Error::missing)?;
            goal.text = None;
            goal.message = None;
            goal.target_pick = target_pick;
            goal.model_intent = intent;
            if !goal.edits.is_empty() || matches!(edit, SourceEdit::Create { .. }) {
                return Err(Error::missing());
            }
            goal.edits.push(edit);
            goal.validate()?;
            let base = row["base_preview_id"].as_str().ok_or_else(Error::missing)?;
            let (commit, tree) =
                verified_tree(store.root(), &tx, base)?.ok_or_else(Error::missing)?;
            if commit != goal.source_commit_id {
                return Err(Error::missing());
            }
            let edit = &goal.edits[0];
            let path = edit.path();
            let before = tree
                .files
                .get(&format!("source/{path}"))
                .and_then(|b| std::str::from_utf8(b).ok())
                .ok_or_else(Error::missing)?;
            let patched = edit.apply(Some(before))?;
            let frozen_goal = serde_json::to_string(&goal)?;
            if may_repair {
                review.as_mut().ok_or_else(Error::missing)?.repair =
                    RepairGrant::edit(base, &frozen_goal, edit, before, &patched);
            }
            if tx.execute(
                "UPDATE attempts SET goal=?1 WHERE id=?2 AND goal=?3 AND checkpoint IS NULL",
                params![frozen_goal, id, row["goal"].as_str()],
            )? != 1
            {
                return Err(Error::missing());
            }
            let change_count = match edit {
                SourceEdit::ReplaceMany { changes, .. } => format!("共 {} 处", changes.len()),
                _ => String::new(),
            };
            let scope = goal
                .target_pick
                .map(|n| format!(" · 修改标注 {n} 所在零件"))
                .unwrap_or_default();
            progress(
                &tx,
                row,
                &format!("已核对 {path} 的修改{change_count}{scope}，准备隔离构建子版"),
                SourceObservation::PatchSource {
                    path: path.into(),
                    sha256: hash(patched.as_bytes()),
                },
            )?;
            Some(store::attempt(&tx, id)?)
        }
        other => {
            let (status, message) = match other {
                Ok(Outcome::Reply(text)) => (
                    "completed",
                    format!("{}{text}", super::history::REPLY_PREFIX),
                ),
                Err(reason) if root => ("failed", format!("未新建模型。{reason}")),
                Err(reason) => ("failed", format!("未修改所选版本。{reason}")),
                _ => return Err(Error::missing()),
            };
            let event = store::event(
                &tx,
                sid,
                id,
                None,
                "progress",
                json!({"input_revision":rev,"stage":"model_reply","message":message}),
            )?;
            if status == "completed" {
                tx.execute(
                    "UPDATE model_turns SET reply_event_id=?1 WHERE attempt_id=?2",
                    params![event["id"].as_i64().ok_or_else(Error::missing)?, id],
                )?;
            }
            store::finish_attempt(&tx, id, sid, status)?;
            None
        }
    };
    tx.commit()?;
    Ok(next.map(|job| Planned { job, review }))
}
