//! A bounded window of whole attempts. The backwards revision cursor is
//! independent of the live event cursor, including late events on old attempts.
use super::{project_dialogue, run};
use crate::store::{self, Error, Result, Store};
use axum::{
    Json,
    extract::{Path, Query, State, rejection::QueryRejection},
};
use rusqlite::{Connection, params};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{collections::BTreeSet, sync::Arc};

#[derive(Deserialize, Default)]
#[serde(deny_unknown_fields)]
pub(super) struct Page {
    before_revision: Option<i64>,
    after: Option<i64>,
}

pub(super) async fn read(
    State(store): State<Arc<Store>>,
    Path(sid): Path<String>,
    query: std::result::Result<Query<Page>, QueryRejection>,
) -> Result<Json<Value>> {
    let Query(page) = query.map_err(|_| Error::invalid("Invalid review cursor"))?;
    if page.after.is_some_and(|n| n < 0)
        || page
            .before_revision
            .is_some_and(|n| n <= 0 || page.after.is_some())
    {
        return Err(Error::invalid("Use one review cursor at a time"));
    }
    run(store, move |store| {
        history(&*store.connection()?, &sid, page)
    })
    .await
    .map(Json)
}

const WINDOW: usize = 12;

fn history(conn: &Connection, sid: &str, page: Page) -> Result<Value> {
    let mut status = store::session(conn, sid)?;
    status.as_object_mut().unwrap().remove("checkpoint");
    let mut owners = BTreeSet::new();
    let mut before = None;
    let mut events = Vec::new();
    let mut has_more = false;
    let mut updates = BTreeSet::new();
    let cursor;
    if let Some(after) = page.after {
        events = store::events_after(conn, sid, after, 1001)?;
        has_more = events.len() > 1000;
        events.truncate(1000);
        cursor = events.last().map_or(after, |e| e["id"].as_i64().unwrap());
        for event in &events {
            let aid = event["attempt_id"].as_str().unwrap().to_owned();
            if matches!(
                event["kind"].as_str(),
                Some("preview" | "attempt_started" | "attempt_corrected" | "attempt_resumed")
            ) {
                owners.insert(aid.clone());
            }
            updates.insert(aid);
            if let Some(previous) = event["payload"]["previous_attempt_id"].as_str() {
                updates.insert(previous.to_owned());
            }
        }
        if let Some(current) = status["current_attempt_id"].as_str() {
            updates.insert(current.to_owned());
        }
    } else {
        let mut stmt = conn.prepare(
            "SELECT id,input_revision FROM attempts
             WHERE session_id=?1 AND input_revision<?2 ORDER BY input_revision DESC LIMIT ?3",
        )?;
        let mut rows = stmt.query(params![
            sid,
            page.before_revision.unwrap_or(i64::MAX),
            WINDOW + 1
        ])?;
        let mut oldest = None;
        while let Some(row) = rows.next()? {
            if owners.len() == WINDOW {
                before = oldest;
                break;
            }
            owners.insert(row.get::<_, String>(0)?);
            oldest = Some(row.get::<_, i64>(1)?);
        }
        cursor = conn.query_row(
            "SELECT coalesce(max(id),0) FROM events WHERE session_id=?1",
            [sid],
            |r| r.get::<_, i64>(0),
        )?;
        updates.clone_from(&owners);
    }
    // Repeated failed answers can push their original ask off the page.
    // Pin only that exact attempt without moving the pagination cursor.
    if page.before_revision.is_none()
        && let Some(ask) = status["recoverable_question_id"].as_str()
    {
        owners.insert(ask.to_owned());
        updates.insert(ask.to_owned());
    }
    // Keep the last good model even after many attempts without an output.
    // A clarification may also be pinned to a much older branch.
    let current = if page.before_revision.is_none() && page.after.is_none() {
        status["current_preview_id"].as_str()
    } else {
        None
    };
    let previews = if owners.is_empty() && current.is_none() {
        vec![]
    } else {
        let mut stmt = conn.prepare(
            "WITH chosen(id) AS (
                SELECT id FROM previews WHERE session_id=?1 AND attempt_id IN (SELECT value FROM json_each(?2))
                UNION SELECT ?3 WHERE ?3 IS NOT NULL
             )
             SELECT id FROM chosen
             UNION SELECT base_preview_id FROM previews WHERE session_id=?1 AND id IN chosen AND base_preview_id IS NOT NULL
             UNION SELECT base_preview_id FROM attempts WHERE session_id=?1 AND id IN (SELECT value FROM json_each(?2))
                   AND base_preview_id IS NOT NULL"
        )?;
        let ids = stmt
            .query_map(
                params![sid, serde_json::to_string(&owners)?, current],
                |r| r.get(0),
            )?
            .collect::<rusqlite::Result<Vec<String>>>()?;
        store::review_previews(conn, sid, &ids)?
    };
    for preview in &previews {
        updates.insert(preview["attempt_id"].as_str().unwrap().to_owned());
    }
    let ids = serde_json::to_string(&updates)?;
    if page.after.is_none() {
        let mut stmt = conn.prepare(
            "SELECT id,attempt_id,preview_id,kind,payload FROM events
             WHERE session_id=?1 AND attempt_id IN (SELECT value FROM json_each(?2)) ORDER BY id",
        )?;
        events = stmt
            .query_map(params![sid, ids], |row| store::event_row(row, sid))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
    }
    let attempts = attempts(conn, sid, &ids)?;
    // A saved chat message need not own an attempt or advance the event stream.
    // This indexed watermark lets existing reconnect/refresh reads repair missed tab notices.
    let message_cursor: i64 = conn.query_row(
        "SELECT coalesce(max(id),0) FROM conversation_messages WHERE session_id=?1",
        [sid],
        |row| row.get(0),
    )?;
    Ok(
        json!({"status":status, "attempts":attempts, "previews":previews, "events":events,
              "message_cursor":message_cursor,
              "before_revision":before, "event_cursor":cursor, "has_more_events":has_more}),
    )
}

fn attempts(conn: &Connection, sid: &str, ids: &str) -> Result<Vec<Value>> {
    // Manual drafts use the acceptance event even when a later incremental
    // page only contains the completion. Preserve its original identity.
    let mut stmt = conn.prepare(
        "SELECT a.id,a.input_revision,a.base_preview_id,a.goal,a.state,a.checkpoint,
                w.attempt_id IS NOT NULL, e.id,e.kind,e.payload,
                (SELECT p.id FROM previews p WHERE p.session_id=a.session_id AND p.attempt_id=a.id
                 AND p.input_revision=a.input_revision AND a.state='completed' ORDER BY p.rowid LIMIT 1)
         FROM attempts a
         LEFT JOIN remote_worker_jobs w ON w.attempt_id=a.id AND w.state='settled' AND w.kind!='frozen_step'
         LEFT JOIN events e ON e.session_id=a.session_id AND e.attempt_id=a.id
              AND e.kind IN ('attempt_started','attempt_corrected','attempt_resumed')
              AND json_extract(e.payload,'$.submission_id') IS NOT NULL
         WHERE a.session_id=?1 AND a.id IN (SELECT value FROM json_each(?2)) ORDER BY a.input_revision"
    )?;
    let mut rows = stmt.query(params![sid, ids])?;
    let mut result = vec![];
    while let Some(row) = rows.next()? {
        let id: String = row.get(0)?;
        let goal: String = row.get(3)?;
        let mut view = json!({"id":id,"session_id":sid, "input_revision":row.get::<_,i64>(1)?,
            "base_preview_id":row.get::<_,Option<String>>(2)?, "goal":goal,
            "state":row.get::<_,String>(4)?, "checkpoint":row.get::<_,Option<String>>(5)?.map(store::parse).transpose()?});
        if view["state"] == "completed" && row.get::<_, bool>(6)? {
            view["archived_worker_build"] = json!(true);
        }
        if let Some(target) = crate::parameters::target(&goal) {
            view["parameter_edit"] = json!({"parameter_id":target.parameter_id,"value":target.value,
                "result_preview_id":row.get::<_,Option<String>>(10)?});
            if let Some(event) = row.get::<_, Option<i64>>(7)? {
                let payload = store::parse(row.get(9)?)?;
                view["submission_id"] = payload["submission_id"].clone();
                view["acceptance_event"] = json!({"id":event,"session_id":sid,"attempt_id":id,
                    "preview_id":null,"kind":row.get::<_,String>(8)?,"payload":payload});
            }
        }
        project_dialogue(&mut view);
        view.as_object_mut().unwrap().remove("checkpoint");
        if !view["source_dialogue"].is_null()
            || !view["parameter_edit"].is_null()
            || view["archived_worker_build"] == true
        {
            view["goal"] = json!("");
        }
        result.push(view);
    }
    project_build_reviews(conn, sid, &mut result)?;
    project_failed_answers(conn, sid, &mut result)?;
    Ok(result)
}

// A finished attempt describes runner ownership. The final, preview-bound
// review describes what the user can rely on. Read it independently of the
// live cursor (a late event may be the only event on an incremental page).
pub(super) fn project_build_reviews(
    conn: &Connection,
    sid: &str,
    attempts: &mut [Value],
) -> Result<()> {
    let mut indexed = std::collections::BTreeMap::new();
    for row in attempts {
        if matches!(row["state"].as_str(), Some("completed" | "awaiting_input")) {
            let id = row["id"].as_str().ok_or_else(Error::missing)?.to_owned();
            indexed.insert(id, row);
        }
    }
    if indexed.is_empty() {
        return Ok(());
    }
    let ids: Vec<_> = indexed.keys().collect();
    let mut stmt = conn.prepare(
        "SELECT e.attempt_id, p.input_revision, json_extract(e.payload,'$.build_review')
           FROM events e JOIN previews p ON p.id=e.preview_id
            AND p.attempt_id=e.attempt_id AND p.session_id=e.session_id
          WHERE e.session_id=?1 AND e.attempt_id IN (SELECT value FROM json_each(?2))
            AND e.kind='progress' AND json_extract(e.payload,'$.stage')='model_reply'
            AND json_extract(e.payload,'$.input_revision')=p.input_revision
            AND json_extract(e.payload,'$.build_review') IN ('draft','incomplete','reply')
          ORDER BY e.id",
    )?;
    let mut rows = stmt.query(params![sid, serde_json::to_string(&ids)?])?;
    while let Some(row) = rows.next()? {
        let id: String = row.get(0)?;
        let revision: i64 = row.get(1)?;
        if let Some(attempt) = indexed.get_mut(&id)
            && attempt["input_revision"] == revision
        {
            attempt["build_review"] = json!(row.get::<_, String>(2)?);
        }
    }
    Ok(())
}

// A build may replace its provisional goal before failing. Keep the answer
// tied to the immutable dispatch rather than extracting text from that goal.
pub(super) fn project_failed_answers(
    conn: &Connection,
    sid: &str,
    views: &mut [Value],
) -> Result<()> {
    let mut failed = views
        .iter_mut()
        .filter(|v| v["state"] == "failed")
        .map(|v| (v["id"].as_str().unwrap().to_owned(), v))
        .collect::<std::collections::BTreeMap<_, _>>();
    if failed.is_empty() {
        return Ok(());
    }
    let mut stmt = conn.prepare(
        "SELECT i.attempt_id,i.message_id,json_extract(i.context,'$.clarification_of')
           FROM conversation_source_inputs i JOIN conversation_messages m ON m.id=i.message_id
          WHERE m.session_id=?1 AND i.attempt_id IN (SELECT value FROM json_each(?2))
            AND json_type(i.context,'$.clarification_of')='text'
            AND json_extract(i.outcome,'$.status')='accepted'
            AND json_extract(i.outcome,'$.attempt_id')=i.attempt_id",
    )?;
    let ids = serde_json::to_string(&failed.keys().collect::<Vec<_>>())?;
    let mut rows = stmt.query(params![sid, ids])?;
    while let Some(row) = rows.next()? {
        if let Some(view) = failed.get_mut(&row.get::<_, String>(0)?) {
            view["source_dialogue"] = json!({"message_id":row.get::<_, i64>(1)?,
                "clarification_of":row.get::<_, String>(2)?});
            view["goal"] = json!("");
        }
    }
    Ok(())
}

#[cfg(test)]
#[test]
fn old_base_and_late_events_do_not_move_the_history_cursor() -> Result<()> {
    let (_dir, store, sid, pid) = store::source_parameter_tests::declared_archive(true);
    let full = store.preview(&pid)?;
    let conn = store.connection()?;
    let original = full["attempt_id"].as_str().unwrap();
    for (target, rev, review) in [
        (Some(pid.as_str()), 1, "incomplete"),
        (Some(pid.as_str()), 2, "reply"),
        (None, 1, "reply"),
    ] {
        store::event(
            &conn,
            &sid,
            original,
            target,
            "progress",
            json!({"stage":"model_reply","input_revision":rev,"build_review":review}),
        )?;
    }
    for n in 2..=WINDOW + 2 {
        let id = format!("a-{n}");
        conn.execute("INSERT INTO attempts(id,session_id,input_revision,base_preview_id,goal,workspace_path,state)
            VALUES (?1,?2,?3,?4,'review',?1,'completed')",params![id,sid,n,pid])?;
        store::event(
            &conn,
            &sid,
            &id,
            None,
            "attempt_finished",
            json!({"outcome":"completed"}),
        )?;
    }
    let latest = format!("a-{}", WINDOW + 2);
    conn.execute(
        "UPDATE sessions SET current_attempt_id=?1,input_revision=?2 WHERE id=?3",
        params![latest, WINDOW + 2, sid],
    )?;
    conn.execute("UPDATE attempts SET checkpoint=?1 WHERE id=?2", params![
        json!({"schema":"cad-clarification/v1","need":"source_question","message_id":7,"question":"Which face?"}).to_string(), latest])?;
    let head = history(&conn, &sid, Page::default())?;
    assert_eq!(head["before_revision"], 3);
    let ask = head["attempts"].as_array().unwrap().last().unwrap();
    assert_eq!(ask["state"], "awaiting_input");
    assert_eq!(ask["source_dialogue"]["message_id"], 7);
    assert_eq!(ask["base_preview_id"], pid);
    assert!(ask.get("checkpoint").is_none());
    assert_eq!(head["previews"][0]["snapshot"], full["snapshot"]);
    assert!(head["previews"][0].get("source_python").is_none());
    assert!(full.get("source_python").is_some());
    let late = store::event(
        &conn,
        &sid,
        "a-2",
        None,
        "progress",
        json!({"message":"late"}),
    )?;
    let past = history(
        &conn,
        &sid,
        Page {
            before_revision: Some(3),
            after: None,
        },
    )?;
    assert!(past["before_revision"].is_null());
    assert_eq!(past["attempts"][0]["build_review"], "incomplete");
    assert!(past["attempts"][1].get("build_review").is_none());
    assert_eq!(past["attempts"].as_array().unwrap().len(), 2);
    let delta = history(
        &conn,
        &sid,
        Page {
            before_revision: None,
            after: head["event_cursor"].as_i64(),
        },
    )?;
    assert_eq!(delta["events"], json!([late]));
    assert!(delta["previews"].as_array().unwrap().is_empty());
    Ok(())
}
