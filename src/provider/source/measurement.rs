//! Exact, read-only queries on the checked selections of a single revision.
use super::{CadWorker, Picks, Project, RESTART, Store, may_observe, store};
use crate::contract::{CadReviewInput, EntityKind};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{collections::HashSet, sync::Arc};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Pair {
    first_pick: usize,
    second_pick: usize,
}

pub(super) fn eligible_elements(picks: &Picks) -> Vec<usize> {
    let mut seen = HashSet::new();
    picks
        .items
        .iter()
        .enumerate()
        .filter_map(|(index, pick)| {
            let key = pick.reference.as_ref()?;
            (key.kind != EntityKind::Part && seen.insert((&key.kind, &key.entity_id)))
                .then_some(index + 1)
        })
        .collect()
}

pub(super) fn pair(eligible: &[usize], arguments: &str) -> Option<[usize; 2]> {
    if let [a, b] = eligible {
        return (serde_json::from_str::<Value>(arguments).ok()? == json!({})).then_some([*a, *b]);
    }
    let Pair {
        first_pick: a,
        second_pick: b,
    } = serde_json::from_str(arguments).ok()?;
    (a != b && eligible.contains(&a) && eligible.contains(&b)).then_some([a, b])
}

// Recoverable tool failures are never measurement evidence. Never expose
// raw worker errors, job paths, or an unverified geometry response.
pub(super) fn unavailable(
    tool: &str,
    error: store::Error,
) -> std::result::Result<Value, &'static str> {
    let retry = match error.code {
        "cad_busy" | "cad_timeout" => {
            "No measurement. Retry later, use another tool, or explain the limitation."
        }
        "cad_query_too_large" | "cad_query_failed" => {
            "No verified measurement. Use another tool or explain the limitation."
        }
        _ => return Err(RESTART),
    };
    Ok(json!({"tool":tool,"ok":false,"code":error.code,"retry":retry}))
}

pub(super) async fn gap(
    store: &Arc<Store>,
    row: &Value,
    project: &Project,
    cad: &CadWorker,
    pair: [usize; 2],
    scope: Option<&crate::project_runtime::Scope>,
) -> std::result::Result<Value, &'static str> {
    let base = row["base_preview_id"].as_str().ok_or(RESTART)?;
    let [a, b] = pair;
    let left = project.picks.get(a).ok_or(RESTART)?;
    let right = project.picks.get(b).ok_or(RESTART)?;
    let references = [
        left.reference.clone().ok_or(RESTART)?,
        right.reference.clone().ok_or(RESTART)?,
    ];
    let checked = match cad
        .model_query(
            store.clone(),
            base.to_owned(),
            CadReviewInput::MeasureGap { references },
            scope,
        )
        .await
    {
        Ok(checked) => checked,
        Err(error) => return unavailable("measure_gap", error),
    };
    if checked["cad_identity"] != project.identity || checked["preview_id"] != base {
        return Err(RESTART);
    }
    let result = &checked["result"];
    let mm = result["distance_mm"].as_f64().ok_or(RESTART)?;
    let display = if mm > 0. && mm < 0.000001 {
        format!("{mm:.3e}")
    } else {
        format!("{mm:.6}")
            .trim_end_matches('0')
            .trim_end_matches('.')
            .to_owned()
    };
    let note = if mm == 0. {
        "。零距离不能证明实体重叠。"
    } else {
        "。"
    };
    let message = format!(
        "修订 {} · 标注 {a}（{}）与 {b}（{}）的最短距离为 {display} mm{note}",
        project.revision,
        left.part.as_deref().ok_or(RESTART)?,
        right.part.as_deref().ok_or(RESTART)?
    );
    let receipt = json!({"tool":"measure_gap","ok":true,"revision":project.revision,
        "picks":pair,"distance_mm":mm,"points_mm":result["points_mm"]});
    record(store, row, message, receipt)
}

// Two distinct owners need no model-supplied identifiers. With more
// references the model names only the two numbered picks it needs.
pub(super) fn owners(picks: &Picks, arguments: &str) -> Option<[String; 2]> {
    if let [a, b] = picks.owners.as_slice() {
        return (serde_json::from_str::<Value>(arguments).ok()? == json!({}))
            .then(|| [a.clone(), b.clone()]);
    }
    let pair: Pair = serde_json::from_str(arguments).ok()?;
    let a = picks.get(pair.first_pick)?.part.as_ref()?;
    let b = picks.get(pair.second_pick)?.part.as_ref()?;
    (a != b).then(|| [a.clone(), b.clone()])
}

// Keep the kernel receipt visible even if the following model call fails.
// Only the compact result, never the preview ID or BREP, goes to the model.
pub(super) async fn interference(
    store: &Arc<Store>,
    row: &Value,
    project: &Project,
    cad: &CadWorker,
    parts: [String; 2],
    scope: Option<&crate::project_runtime::Scope>,
) -> std::result::Result<Value, &'static str> {
    let base = row["base_preview_id"].as_str().ok_or(RESTART)?;
    let checked = match cad
        .model_query(
            store.clone(),
            base.to_owned(),
            CadReviewInput::PartInterference {
                parts: parts.clone(),
            },
            scope,
        )
        .await
    {
        Ok(checked) => checked,
        Err(error) => return unavailable("check_interference", error),
    };
    if checked["cad_identity"] != project.identity || checked["preview_id"] != base {
        return Err(RESTART);
    }
    let (message, receipt) = describe(&checked, project, &parts)?;
    record(store, row, message, receipt)
}

pub(super) fn describe(
    checked: &Value,
    project: &Project,
    parts: &[String; 2],
) -> std::result::Result<(String, Value), &'static str> {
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
    Ok((message, receipt))
}

// Measurements are receipts for the selected parent. They never retarget
// a later preview or constitute an edit instruction.
fn record(
    store: &Store,
    row: &Value,
    message: String,
    receipt: Value,
) -> std::result::Result<Value, &'static str> {
    let base = row["base_preview_id"].as_str().ok_or(RESTART)?;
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
        || !may_observe(&tx, id, &frozen)
    {
        return Err(RESTART);
    }
    store::event(
        &tx,
        sid,
        id,
        None,
        "progress",
        json!({"input_revision":rev,
        "stage":"model_reply","message":message,"measured_preview_id":base,"measurement":receipt}),
    )
    .map_err(|_| RESTART)?;
    tx.commit().map_err(|_| RESTART)?;
    Ok(receipt)
}
