//! Managed planning submits one root file or a patch from one bounded read.
//! Only the existing mount-free CAD runner executes project source.
use super::{RESTART, Selection, creation::Wire, live::Turn, transport, transport_message};
use crate::{
    cad_review::CadWorker,
    contract::CadReviewInput,
    project_dialogue::ProjectDialogue,
    snapshot::hash,
    source_edit::{
        Picks, SourceEdit, SourceGoal, SourceObservation, read_excerpt, validate_source_path,
    },
    source_git::verified_tree,
    source_project::{ManagedRoot, NATIVE_VERSION, SourceEngine},
    store::{self, Error, Result, Store},
};
use rusqlite::{Connection, OptionalExtension, params};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{collections::BTreeMap, sync::Arc};

mod dialogue;
mod repair;
pub(crate) use repair::{DraftError, repair_failed};

const INVALID: &str = "模型没有给出可核对的源码操作";
const UNSUPPORTED: &str = "请打开有可读 model.py 和已归档几何的受管源码版本";
const CONFLICT: &str = "没有在刚读取的源码里找到唯一匹配的片段，请重新说明修改";
const MAX_READS: usize = 3;
const MAX_CALLS: usize = 5;
const EXHAUSTED: &str = "本轮工具请求已用完。未生成新版本，请缩小选区或补充目标后继续。";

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
                         AND f.display_name='model.py' AND f.content=CAST(?6 AS BLOB))))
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
    let (text, tags, revision, event, prior, result): (String, Value, i64, Value, Value, Value) = db.query_row(
        "SELECT m.text,m.attachments,c.input_revision,e.payload,p.parameters,c.parameters
         FROM previews c
         JOIN previews p ON p.id=c.base_preview_id AND p.session_id=c.session_id
         JOIN attempts a ON a.id=c.attempt_id AND a.session_id=c.session_id
         JOIN conversation_source_inputs i ON i.attempt_id=a.id
         JOIN conversation_messages m ON m.id=i.message_id AND m.session_id=c.session_id
         JOIN preview_source_commits g ON g.preview_id=p.id
         JOIN preview_source_commits child ON child.preview_id=c.id
         JOIN preview_snapshots s ON s.preview_id=c.id
         JOIN preview_snapshots b ON b.preview_id=p.id
         JOIN events e ON e.attempt_id=a.id AND e.preview_id=c.id AND e.kind='preview'
         WHERE c.id=?1 AND c.session_id=?2 AND p.id=?3 AND g.commit_id=?4
            AND a.state='completed' AND a.base_preview_id=p.id AND a.input_revision=c.input_revision
            AND json_extract(s.cad_identity,'$.version')=?5 AND json_extract(b.cad_identity,'$.version')=?5
            AND json_extract(i.outcome,'$.decision')='provider_source'
            AND json_extract(i.outcome,'$.attempt_id')=a.id
            AND json_extract(i.context,'$.expected_input_revision')+1=c.input_revision
            AND json_extract(i.context,'$.source_commit_id')=g.commit_id
            AND json_extract(i.context,'$.base_preview_id')=p.id",
        params![candidate,sid,base,commit,NATIVE_VERSION],
        |r| Ok((r.get(0)?,store::parse(r.get(1)?)?,r.get(2)?,store::parse(r.get(3)?)?,
            store::parse(r.get(4)?)?,store::parse(r.get(5)?)?)),
    ).optional()?.ok_or_else(stale)?;
    let mut previous = json!({"candidate_revision":revision,"request":text});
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
    // Only references from this parent. Notes, views, scripts and private IDs stay local.
    let refs = tags
        .as_array()
        .ok_or_else(stale)?
        .iter()
        .enumerate()
        .map(|(i, tag)| {
            let r = &tag["source"]["annotation"]["reference"];
            if tag["preview_id"] != base || r["preview_id"] != base {
                return Err(stale());
            }
            Ok(json!({"pick":i+1,"kind":r["kind"],"entity":r["entity_id"]}))
        })
        .collect::<Result<Vec<_>>>()?;
    if !refs.is_empty() {
        previous["picks"] = json!(refs);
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
    let (identity, revision, redo): (Value, i64, Option<String>) = db.query_row(
        "SELECT s.cad_identity,p.input_revision,json_extract(i.context,'$.correction_of')
         FROM preview_snapshots s JOIN previews p ON p.id=s.preview_id
         JOIN conversation_source_inputs i ON i.attempt_id=?2 WHERE p.id=?1",
        params![base, id],
        |r| Ok((store::parse(r.get(0)?)?, r.get(1)?, r.get(2)?)),
    )?;
    let (commit, tree) = verified_tree(store.root(), &db, base)?.ok_or_else(Error::missing)?;
    if commit != goal.source_commit_id {
        return Err(Error::missing());
    }
    let picks = Picks::for_message(&db, base, &identity, &commit, &message.attachments)?;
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
        || files.values().map(String::len).sum::<usize>()
            > crate::source_checkpoint::MAX_SOURCE_BYTES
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

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Patch {
    before: String,
    after: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Inspect {
    pick: usize,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct EditPatch {
    before: String,
    after: String,
    target_pick: Option<usize>,
    #[serde(default)]
    intent: String,
}

enum Outcome {
    BoxCopy(Value),
    Reported,
    Reply(String),
    Build(SourceGoal),
    Create(ManagedRoot),
    Ask(String, super::Question),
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

async fn propose_root(
    store: &Store,
    row: &Value,
    selected: &Selection,
    live: &Turn,
) -> std::result::Result<Outcome, &'static str> {
    let mut input = json!({});
    let turn = dialogue::open(store, row, selected, &mut input)?;
    match request(store, row, selected, live, &input, false, false).await? {
        Wire::Call { tool, arguments } if tool == "create_and_build" => {
            let Create { engine, model_py } =
                serde_json::from_str(&arguments).map_err(|_| INVALID)?;
            if model_py.len() > ManagedRoot::MAX_GENERATED_BYTES {
                return Err(INVALID);
            }
            Ok(Outcome::Create(
                ManagedRoot::new(engine, model_py).ok_or(INVALID)?,
            ))
        }
        Wire::Call { tool, arguments } if tool == "ask" => {
            dialogue::pause(&arguments, turn, &input)
        }
        Wire::Reply { reply } if !reply.trim().is_empty() => Ok(Outcome::Reply(reply)),
        _ => Err(INVALID),
    }
}

async fn request(
    store: &Store,
    row: &Value,
    selected: &Selection,
    live: &Turn,
    input: &Value,
    freecad: bool,
    can_read: bool,
) -> std::result::Result<Wire, &'static str> {
    let id = row["id"].as_str().ok_or(RESTART)?;
    let rev = row["input_revision"].as_i64().ok_or(RESTART)?;
    let payload = {
        let db = store.connection().map_err(|_| RESTART)?;
        store::fence(&db, id, rev, true).map_err(|_| RESTART)?;
        let state = selected.config.lock().unwrap();
        let c = state
            .as_ref()
            .filter(|c| c.version == selected.version)
            .ok_or(RESTART)?;
        serde_json::to_vec(&json!({"base":c.base,"key":c.key,"model":c.model,
                "managed_root":row["base_preview_id"].is_null(), "managed_source":true,"stream":true,
                "freecad":freecad,"can_read":can_read,"input":input}))
        .map_err(|_| INVALID)?
    };
    let output = transport(payload, Some((live, selected)))
        .await
        .map_err(transport_message)?;
    let wire = serde_json::from_slice(&output.raw).map_err(|_| INVALID)?;
    // A completed explanation belongs in history even if a later tool fails.
    // The provisional prefix cannot create a reply or supply arguments.
    if let Some(text) = output.comment.filter(|v| !v.trim().is_empty()) {
        let db = store.connection().map_err(|_| RESTART)?;
        let frozen = store::fence(&db, id, rev, true).map_err(|_| RESTART)?;
        let state = selected.config.lock().unwrap();
        if state.as_ref().is_none_or(|c| c.version != selected.version) {
            return Err(RESTART);
        }
        let sid = frozen["session_id"].as_str().ok_or(RESTART)?;
        store::event(&db, sid, id, None, "progress",
            json!({"input_revision": rev, "stage": "model_comment","message":text}))
            .map_err(|_| RESTART)?;
    }
    Ok(wire)
}

async fn propose_box(
    store: &Store,
    row: &Value,
    selected: &Selection,
    live: &Turn,
) -> std::result::Result<Outcome, &'static str> {
    let (target, text) = {
        let db = store.connection().map_err(|_| RESTART)?;
        crate::fcstd_box::Target::bound(&db, row).map_err(|_| RESTART)?
    };
    let mut input = json!({"text":text,"revision":target.revision,"selected_box": {
        "part":target.part,"mm":target.params["boxes"][&target.part]
    }});
    let turn = dialogue::open(store, row, selected, &mut input)?;
    match request(store, row, selected, live, &input, true, false).await? {
        Wire::Call { tool, arguments } if tool == "ask" => {
            dialogue::pause(&arguments, turn, &input)
        }
        Wire::Reply { reply } if !reply.trim().is_empty() => Ok(Outcome::Reply(reply)),
        Wire::Call { tool, arguments } if tool == "set_box_dimension" => {
            let change = serde_json::from_str(&arguments).map_err(|_| INVALID)?;
            target
                .edit(change)
                .map(Outcome::BoxCopy)
                .ok_or("请核对旧尺寸，单次只改一个长、宽或高，目标为 0.1 至 1000 毫米。")
        }
        _ => Err(INVALID),
    }
}

// Two distinct owners need no model-supplied identifiers. With more
// references the model names only the two numbered picks it needs.
fn measurement_pair(picks: &Picks, arguments: &str) -> Option<[String; 2]> {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Pair {
        first_pick: usize,
        second_pick: usize,
    }
    if let [a, b] = picks.owners.as_slice() {
        return (serde_json::from_str::<Value>(arguments).ok()? == json!({}))
            .then(|| [a.clone(), b.clone()]);
    }
    let pair: Pair = serde_json::from_str(arguments).ok()?;
    let a = &picks.get(pair.first_pick)?.part;
    let b = &picks.get(pair.second_pick)?.part;
    (a != b).then(|| [a.clone(), b.clone()])
}

// Keep the kernel receipt visible even if the following model call fails.
// Only the compact result, never the preview ID or BREP, goes to the model.
async fn measure(
    store: &Arc<Store>,
    row: &Value,
    project: &Project,
    cad: &CadWorker,
    parts: [String; 2],
) -> std::result::Result<Value, &'static str> {
    let base = row["base_preview_id"].as_str().ok_or(RESTART)?;
    let checked = cad
        .query(
            store.clone(),
            base.to_owned(),
            CadReviewInput::PartInterference {
                parts: parts.clone(),
            },
        )
        .await
        .map_err(|_| "未能计算同版实体交集，请重新选择两件后重试。")?;
    if checked["cad_identity"] != project.identity || checked["preview_id"] != base {
        return Err(RESTART);
    }
    let volume = checked["result"]["volume_mm3"].as_f64().ok_or(RESTART)?;
    let gap = checked["result"]["minimum_gap_mm"].as_f64();
    let verdict = match gap {
        _ if volume > 0.0 => "存在体积干涉，最小间隙 0 mm".to_string(),
        Some(0.0) => "无体积干涉，内核容差内最小间隙 0 mm".to_string(),
        Some(mm) => format!("无体积干涉，最小间隙 {mm} mm"),
        None => "未检出体积干涉，最小间隙未知".to_string(),
    };
    let message = format!(
        "FreeCAD 修订 {} · {} 与 {} · {verdict}，交集体积 {volume} mm³。",
        project.revision, parts[0], parts[1]
    );
    let receipt = json!({"tool":"check_interference","ok":true,"revision":project.revision,
        "parts":parts,"volume_mm3":volume,"minimum_gap_mm":gap,"overlap":volume > 0.0});
    let id = row["id"].as_str().ok_or(RESTART)?;
    let sid = row["session_id"].as_str().ok_or(RESTART)?;
    let rev = row["input_revision"].as_i64().ok_or(RESTART)?;
    let mut db = store.connection().map_err(|_| RESTART)?;
    let tx = db
        .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
        .map_err(|_| RESTART)?;
    let frozen = store::fence(&tx, id, rev, true).map_err(|_| RESTART)?;
    if frozen["goal"] != row["goal"]
        || frozen["base_preview_id"] != base
        || !authorized(&tx, id, &frozen)
    {
        return Err(RESTART);
    }
    store::event(&tx, sid, id, None, "progress", json!({"input_revision":rev,
        "stage":"scripted_reply","message":message,"measured_preview_id":base,"measurement":receipt}))
        .map_err(|_| RESTART)?;
    tx.commit().map_err(|_| RESTART)?;
    Ok(receipt)
}

async fn propose(
    store: &Arc<Store>,
    row: &Value,
    selected: &Selection,
    live: &Turn,
    cad: Option<Arc<CadWorker>>,
) -> std::result::Result<Outcome, &'static str> {
    let mut goal = row["goal"]
        .as_str()
        .and_then(SourceGoal::read)
        .ok_or(RESTART)?;
    let project = project(store, row, &goal).map_err(|err| match err.code {
        "source_pick" => "标注和当前版本无法对应，请在同一版重新勾选面、边或零件。",
        _ => UNSUPPORTED,
    })?;
    let files = &project.files;
    let freecad = project.native_parameters.is_some();
    let picks = &project.picks;
    let mut input = json!({"text":goal.text.take().ok_or(RESTART)?,
        "revision":project.revision,"units":"mm","files":files.keys().collect::<Vec<_>>()});
    if let Some(previous) = &project.correction {
        input["redo"] = previous.clone();
    }
    if freecad {
        input["model_lines"] = json!(files["model.py"].lines().count());
    }
    if !picks.items.is_empty() {
        input["picks"] = json!(picks.items.iter().map(|p| &p.summary).collect::<Vec<_>>());
    }
    if picks.multipart() {
        input["multipart"] = json!(true);
        if picks.owners.is_empty() {
            input["edit_blocked"] = json!("Select a part, face or edge to edit.");
        }
        if picks.owners.len() > 1 {
            input["choose_target"] = json!(true);
            if cad.is_some() {
                input["can_measure"] = json!(true);
            }
        }
    }
    let turn = dialogue::open(store, row, selected, &mut input)?;
    goal.message = None;
    // Restore the previous read only from the same verified source tree.
    let mut observed = dialogue::restore_read(&project, &mut input)?;
    let mut retry = false;
    let mut reads = 0;
    let id = row["id"].as_str().ok_or(RESTART)?;
    let rev = row["input_revision"].as_i64().ok_or(RESTART)?;
    for remaining in (0..MAX_CALLS).rev() {
        input["calls_after_this"] = json!(remaining);
        input["reads_left"] = json!(MAX_READS - reads);
        let wire = request(
            store,
            row,
            selected,
            live,
            &input,
            freecad,
            reads < MAX_READS,
        )
        .await?;
        input.as_object_mut().unwrap().remove("error");
        if let Wire::Call { tool, .. } = &wire {
            input["last_tool"] = json!(tool);
        }
        match wire {
            Wire::Call { tool, arguments } if tool == "ask" => {
                return dialogue::pause(&arguments, turn, &input);
            }
            Wire::Reply { reply } if !reply.trim().is_empty() => return Ok(Outcome::Reply(reply)),
            Wire::Call { tool, arguments }
                if tool == "check_interference" && input["can_measure"] == true =>
            {
                let Some(parts) = measurement_pair(picks, &arguments) else {
                    let retry = if picks.owners.len() == 2 {
                        "Both parts are bound. Use {}."
                    } else {
                        "Choose first_pick and second_pick on different parts."
                    };
                    input["error"] =
                        json!({"tool":tool,"ok":false,"code":"invalid_pair","retry":retry});
                    continue;
                };
                live.running(&tool);
                input.as_object_mut().unwrap().remove("can_measure");
                input["measurement"] =
                    measure(store, row, &project, cad.as_deref().ok_or(RESTART)?, parts).await?;
                // A measurement is evidence about the parent, not a request to
                // edit it. The next action remains the model's choice.
                if remaining == 0 {
                    return Ok(Outcome::Reported);
                }
            }
            Wire::Call { tool, arguments }
                if tool == "inspect_pick" && reads < MAX_READS && !picks.items.is_empty() =>
            {
                reads += 1;
                let Inspect { pick } = serde_json::from_str(&arguments).map_err(|_| INVALID)?;
                let Some(item) = picks.get(pick) else {
                    input["error"] = json!({"tool":tool,"ok":false,"code":"unknown_pick","retry":"Use a number in picks."});
                    continue;
                };
                live.running(&tool);
                let db = store.connection().map_err(|_| RESTART)?;
                let frozen = store::fence(&db, id, rev, true).map_err(|_| RESTART)?;
                let sid = frozen["session_id"].as_str().ok_or(RESTART)?;
                store::event(
                    &db,
                    sid,
                    id,
                    None,
                    "progress",
                    json!({"input_revision":rev,"stage":"source_tool","tool":tool,
                           "message":format!("已读取标注 {pick} 的几何信息 · {}", item.part)}),
                )
                .map_err(|_| RESTART)?;
                input["geometry"][pick.to_string()] =
                    json!({"tool":tool,"ok":true,"data":item.detail});
            }
            Wire::Call { tool, arguments } if tool == "read_source" && reads < MAX_READS => {
                let Read {
                    path,
                    first_line,
                    last_line,
                    find,
                } = serde_json::from_str(&arguments).map_err(|_| INVALID)?;
                let path = match path {
                    Some(name) => name,
                    None if files.len() == 1 => "model.py".into(),
                    None => return Err(INVALID),
                };
                let file = files.get(&path).ok_or(INVALID)?;
                live.running(&tool);
                reads += 1;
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
                    // Never authorize a patch against a window preceding a failed read.
                    observed = None;
                    input.as_object_mut().unwrap().remove("read");
                    input["error"] = if reads == MAX_READS {
                        json!({"tool":tool,"ok":false,"code":"read_limit","retry":"No source window left. The user can clarify the feature or location."})
                    } else if window.is_err() {
                        json!({"tool":tool,"ok":false,"code":"invalid_range","retry":"Use a shorter range of 1–64 lines or a shorter search."})
                    } else {
                        json!({"tool":tool,"ok":false,"code":"not_found","retry":"Change the literal or line range."})
                    };
                    continue;
                };
                let db = store.connection().map_err(|_| RESTART)?;
                store::fence(&db, id, rev, true).map_err(|_| RESTART)?;
                progress(
                    &db,
                    row,
                    &format!("读取所选版本 {path} 第 {first_line}–{end} 行"),
                    SourceObservation::ReadSource {
                        path: path.clone(),
                        first_line,
                        last_line: end,
                        sha256: hash(file.as_bytes()),
                    },
                )
                .map_err(|_| RESTART)?;
                input["read"] = json!({"tool":tool,"ok":true,"path":path,"first_line":first_line,"last_line":end,"lines":lines});
                project.add_lengths(&mut input["read"], &lines);
                observed = Some((path, lines));
            }
            Wire::Call { tool, arguments } if tool == "patch_and_build" => {
                let (path, lines) = observed.as_ref().ok_or(INVALID)?;
                let EditPatch {
                    before,
                    after,
                    target_pick,
                    intent,
                } = serde_json::from_str(&arguments).map_err(|_| INVALID)?;
                goal.target_pick = target_pick;
                let intent = intent.trim();
                goal.model_intent = (freecad
                    && !intent.is_empty()
                    && intent.chars().count() <= 160
                    && !intent.chars().any(char::is_control))
                .then(|| intent.to_owned());
                if picks.target(goal.target_pick).is_err() {
                    input["error"] = json!({"tool":tool,"ok":false,"code":"unknown_target",
                        "retry":"Use a pick on the requested part, or clarify the target."});
                    continue;
                }
                let seen = lines.contains(&before);
                let edit = SourceEdit::Replace {
                    path: path.clone(),
                    before,
                    after,
                };
                if !seen
                    || crate::source_edit::validate_edit(&edit).is_err()
                    || edit.apply(Some(&files[path])).is_err()
                {
                    if retry {
                        return Err(CONFLICT);
                    }
                    retry = true;
                    input["error"] = json!({"tool":tool,"ok":false,"code":"patch_conflict","retry":"Quote a unique exact fragment from read.lines."});
                    continue;
                }
                goal.edits.push(edit);
                goal.validate().map_err(|_| INVALID)?;
                return Ok(Outcome::Build(goal));
            }
            _ => return Err(INVALID),
        }
    }
    Err(EXHAUSTED)
}

// Resolve the provisional text attempt once. The original message and parent
// stay in SQLite. No provider selection or source excerpt is a Worker secret.
pub(crate) async fn plan(
    store: Arc<Store>,
    row: &Value,
    selected: Selection,
    cad: Option<Arc<CadWorker>>,
) -> Result<Option<Value>> {
    let id = row["id"].as_str().ok_or_else(Error::missing)?;
    let sid = row["session_id"].as_str().ok_or_else(Error::missing)?;
    let rev = row["input_revision"].as_i64().ok_or_else(Error::missing)?;
    let root = row["base_preview_id"].is_null();
    let box_copy = row["goal"] == crate::fcstd_box::GOAL;
    let live = Turn::begin(&store, id, rev)?;
    let result = if box_copy {
        propose_box(&store, row, &selected, &live).await
    } else if root {
        if !authorized(&*store.connection()?, id, row) || !row["checkpoint"].is_null() {
            return Err(Error::missing());
        }
        propose_root(&store, row, &selected, &live).await
    } else {
        propose(&store, row, &selected, &live, cad).await
    };
    let mut db = store.connection()?;
    let tx = db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
    let frozen = store::fence(&tx, id, rev, true)?;
    if frozen["goal"] != row["goal"]
        || if box_copy {
            crate::fcstd_box::Target::bound(&tx, &frozen).is_err()
        } else {
            !authorized(&tx, id, &frozen)
        }
    {
        return Err(Error::missing());
    }
    let mut state = selected.config.lock().unwrap();
    let result = if state
        .as_ref()
        .is_some_and(|c| c.version == selected.version)
    {
        result
    } else {
        Err(RESTART)
    };
    let mut pending = None;
    let next = match result {
        Ok(Outcome::BoxCopy(edit)) => {
            // Only this supervised invocation can pass the proposal to the runner.
            // It is not a checkpoint accepted from an agent or HTTP client.
            let mut job = frozen;
            job["box_edit"] = edit;
            Some(job)
        }
        Ok(Outcome::Ask(question, binding)) => {
            let checkpoint = json!({
                "schema":crate::contract::CLARIFICATION_SCHEMA, "question":question,
                "message_id":binding.message_id, "provider_tool":"ask",
                "need":crate::contract::ClarificationNeed::SourceQuestion,
            });
            crate::message_source::pause_for_answer(&tx, &frozen, checkpoint)?;
            pending = Some(binding);
            None
        }
        Ok(Outcome::Create(project)) => {
            project.freeze(&tx, id)?;
            Some(store::attempt(&tx, id)?)
        }
        Ok(Outcome::Build(goal)) => {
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
            if tx.execute(
                "UPDATE attempts SET goal=?1 WHERE id=?2 AND goal=?3 AND checkpoint IS NULL",
                params![serde_json::to_string(&goal)?, id, row["goal"].as_str()],
            )? != 1
            {
                return Err(Error::missing());
            }
            let scope = goal
                .target_pick
                .map(|n| format!(" · 修改标注 {n} 所在零件"))
                .unwrap_or_default();
            progress(
                &tx,
                row,
                &format!("已核对 {path} 的修改{scope}，准备隔离构建子版"),
                SourceObservation::PatchSource {
                    path: path.into(),
                    sha256: hash(patched.as_bytes()),
                },
            )?;
            Some(store::attempt(&tx, id)?)
        }
        Ok(Outcome::Reported) => {
            store::finish_attempt(&tx, id, sid, "completed")?;
            None
        }
        other => {
            let (status, message) = match other {
                Ok(Outcome::Reply(text)) => ("completed", format!("模型回复（未建模） · {text}")),
                Err(reason) if root => ("failed", format!("未新建模型。{reason}")),
                Err(reason) => ("failed", format!("未修改所选版本。{reason}")),
                _ => unreachable!(),
            };
            store::event(
                &tx,
                sid,
                id,
                None,
                "progress",
                json!({"input_revision":rev,"stage":"scripted_reply","message":message}),
            )?;
            store::finish_attempt(&tx, id, sid, status)?;
            None
        }
    };
    tx.commit()?;
    if let Some(config) = state.as_mut().filter(|c| c.version == selected.version) {
        config.remember(sid, pending);
    }
    Ok(next)
}
