//! Only explicit ask suspensions survive an API restart. No credentials, raw
//! tool transcript, provider version or source bytes are written to this table.
use super::{Config, Provider, Question, Selection};
use crate::{
    api::run,
    contract::{CLARIFICATION_SCHEMA, ClarificationNeed},
    snapshot::hash,
    store::{Error, Result, Store, parse},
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

impl Config {
    fn destination(&self) -> String {
        // Both values are normalized printable ASCII. Do not fingerprint the key.
        hash(format!("{}\n{}", self.base, self.model).as_bytes())
    }

    pub(super) fn suspend(
        &self,
        db: &Connection,
        question: &Question,
        resume: Value,
    ) -> Result<()> {
        db.execute(
            "INSERT OR REPLACE INTO model_questions(session_id,attempt_id,destination,generation,resume)
                VALUES (?1,?2,?3,?4,?5)",
            params![question.session_id,question.attempt_id,self.destination(),
                    hash(self.version.as_bytes()),resume.to_string()],
        )?;
        Ok(())
    }

    // A new settings generation always needs fresh consent. Changing
    // destination also discards the old asks, even if switched back later.
    pub(super) fn activate(&self, db: &Connection) -> Result<()> {
        db.execute(
            "DELETE FROM model_questions WHERE destination<>?1",
            [self.destination()],
        )?;
        Ok(())
    }
}

// Keep the actual session cursor monotonic. The old ask is recoverable only
// through its most recent failed answer, never by finding an older question.
pub(crate) fn recoverable(db: &Connection, sid: &str) -> Result<Option<String>> {
    Ok(db
        .query_row(
            "SELECT q.attempt_id FROM model_questions q
         JOIN model_question_claims c ON c.question_id=q.attempt_id
         JOIN sessions s ON s.id=q.session_id
         JOIN attempts f ON f.id=c.answer_id AND f.session_id=s.id
         JOIN conversation_source_inputs i ON i.attempt_id=f.id
         WHERE s.id=?1 AND s.state='idle' AND s.current_attempt_id=f.id
           AND f.state='failed' AND f.input_revision=s.input_revision
           AND s.current_preview_id IS c.head_preview_id
           AND json_extract(i.context,'$.clarification_of')=q.attempt_id
           AND json_extract(i.context,'$.expected_input_revision')+1=f.input_revision
           AND json_extract(i.context,'$.base_preview_id') IS f.base_preview_id
           AND json_extract(i.outcome,'$.attempt_id')=f.id
           AND json_extract(i.outcome,'$.status')='accepted'
           AND NOT EXISTS (SELECT 1 FROM previews p WHERE p.session_id=s.id AND p.attempt_id=f.id)",
            [sid],
            |r| r.get(0),
        )
        .optional()?)
}

fn stale() -> Error {
    Error::new(
        409,
        "source_clarification_stale",
        "请先恢复这条追问，或另发新要求。",
    )
}

#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
enum Action {
    Status {
        expected_input_revision: Option<i64>,
    },
    Authorize {
        expected_input_revision: Option<i64>,
    },
}

impl Selection {
    fn pending(
        &self,
        db: &Connection,
        sid: &str,
        id: &str,
        expected: Option<i64>,
    ) -> Result<Option<(bool, Question)>> {
        let state = self.config.lock().unwrap();
        let config = state
            .as_ref()
            .filter(|c| c.version == self.version)
            .ok_or_else(stale)?;
        // The session cursor, frozen dispatch and final checkpoint must agree.
        // No client-supplied selection, path or transcript enters this query.
        let active = crate::store::session(db, sid)?;
        let revision = active["input_revision"].as_i64().ok_or_else(stale)?;
        let retry = active["recoverable_question_id"] == id;
        if active["state"] != "idle"
            || (active["current_attempt_id"] != id && !retry)
            || expected.is_some_and(|v| v != revision)
            || (retry && expected.is_none())
        {
            return Ok(None);
        }
        let pending = db.query_row(
            "SELECT q.generation, q.resume, a.input_revision, i.message_id,
                    json_extract(i.outcome,'$.decision'), a.base_preview_id,
                    json_extract(i.context,'$.source_commit_id'),
                    json_extract(a.checkpoint,'$.after_build_preview_id'), c.authorized
               FROM model_questions q JOIN sessions s ON s.id=q.session_id
               JOIN attempts a ON a.id=q.attempt_id AND a.session_id=s.id
               LEFT JOIN model_question_claims c ON c.question_id=q.attempt_id
               JOIN conversation_source_inputs i ON i.attempt_id=a.id
               JOIN conversation_messages m ON m.id=i.message_id AND m.session_id=s.id
              WHERE s.id=?1 AND a.id=?2 AND a.state='completed'
                AND ((a.input_revision=s.input_revision AND c.answer_id IS NULL)
                  OR (a.input_revision<s.input_revision AND c.answer_id=s.current_attempt_id))
                AND q.destination=?3 AND json_extract(a.checkpoint,'$.schema')=?4
                AND json_extract(a.checkpoint,'$.need')=?5
                AND json_extract(a.checkpoint,'$.provider_tool')='ask'
                AND (json_type(a.checkpoint,'$.after_build_preview_id') IS NULL
                     OR json_type(a.checkpoint,'$.after_build_preview_id')='text')
                AND json_extract(a.checkpoint,'$.message_id')=i.message_id
                AND json_extract(a.checkpoint,'$.question')=json_extract(q.resume,'$.clarification.question')
                AND json_extract(i.context,'$.base_preview_id') IS a.base_preview_id",
            params![sid,id,config.destination(),CLARIFICATION_SCHEMA,
                serde_json::to_value(ClarificationNeed::SourceQuestion)?.as_str()],
            |r| Ok((r.get::<_,String>(0)? == self.generation() && r.get::<_,Option<bool>>(8)?.unwrap_or(true), Question {
                session_id:sid.to_owned(), attempt_id:id.to_owned(),
                revision,message_id:r.get(3)?,
                target:json!([r.get::<_,String>(4)?,r.get::<_,Option<String>>(5)?,r.get::<_,Option<String>>(6)?]),
                resume:Some(parse(r.get(1)?)?),
            },r.get::<_,Option<String>>(7)?)),
        ).optional()?;
        let Some((authorized, mut question, built)) = pending else {
            return Ok(None);
        };
        if let Some(preview) = built {
            let Some((decision, commit)) =
                crate::message_source::after_build_target(db, sid, id, &preview)?
            else {
                return Ok(None);
            };
            question.target = json!([decision, preview, commit]);
        }
        Ok(Some((authorized, question)))
    }

    pub(crate) fn bind_question(
        db: &Connection,
        selected: Option<&mut Self>,
        sid: &str,
        id: &str,
        expected: i64,
    ) -> Result<()> {
        let selected = selected.ok_or_else(stale)?;
        let Some((true, question)) = selected.pending(db, sid, id, Some(expected))? else {
            return Err(stale());
        };
        selected.answer = Some(question);
        Ok(())
    }
}

pub(crate) async fn handle(
    State(store): State<Arc<Store>>,
    Extension(provider): Extension<Provider>,
    Path((sid, id)): Path<(String, String)>,
    headers: HeaderMap,
    body: Bytes,
) -> Result<Json<Value>> {
    let selected = provider
        .selected(&headers)?
        .ok_or_else(|| Error::new(403, "provider_off", "请先解锁工作台并配置原来的模型。"))?;
    let action: Action =
        serde_json::from_slice(&body).map_err(|_| Error::invalid("请选择查询或恢复追问。"))?;
    Ok(Json(run(store, move |store| {
        let mut db = store.connection()?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let expected = match action {
            Action::Status { expected_input_revision } | Action::Authorize { expected_input_revision } => expected_input_revision
        };
        let status = match selected.pending(&tx, &sid, &id, expected)? {
            None => "stale",
            Some((true,_)) => "ready",
            Some((false,_)) if matches!(action,Action::Status { .. }) => "authorization_required",
            Some((false,_)) => {
                tx.execute("UPDATE model_questions SET generation=?1 WHERE session_id=?2 AND attempt_id=?3",
                            params![selected.generation(),sid,id])?;
                tx.execute("UPDATE model_question_claims SET authorized=1 WHERE question_id=?1", [&id])?;
                "ready"
            }
        };
        tx.commit()?;
        Ok(json!({"session_id":sid,"attempt_id":id,"status":status}))
    }).await?))
}

#[cfg(test)]
#[tokio::test]
async fn failed_answer_keeps_only_the_original_question_until_explicit_recovery() -> Result<()> {
    use super::{Settings, apply};
    use crate::{
        contract::{FinishAttempt, Outcome},
        conversation::{persist, prepared_for_test},
    };
    let (_dir, store, sid, base) = crate::store::source_parameter_tests::declared_archive(true);
    let store = Arc::new(store);
    let commit = crate::source_git::source_commit(&*store.connection()?, &base)?.unwrap();
    let provider = Provider {
        access: Some(hash(b"local")),
        config: Default::default(),
    };
    let save = |model: &str| -> Result<HeaderMap> {
        let Json(config) = apply(
            &store,
            &provider,
            Settings::Save {
                base: "https://example.invalid".into(),
                model: model.into(),
                key: "synthetic".into(),
                share_source: true,
            },
        )?;
        let mut headers = HeaderMap::new();
        headers.insert("x-workbench-access", "local".parse().unwrap());
        headers.insert(
            "x-provider-version",
            config["version"].as_str().unwrap().parse().unwrap(),
        );
        Ok(headers)
    };
    let mut headers = save("one")?;
    let mark = json!({"id":"p","preview_id":base, "source":{"kind":"annotation",
        "annotation":{"reference":{"preview_id":base,"kind":"part","entity_id":"plate"}}}});
    let send = |headers: &HeaderMap, submission: &str, revision: i64, reply: Option<&str>| {
        let payload = json!({"submission_id":submission,"text":submission,"attachments":[],
            "source_context":{"base_preview_id":base,"source_commit_id":commit,
                "expected_input_revision":revision,"clarification_of":reply}});
        let marks = if reply.is_none() {
            vec![mark.clone()]
        } else {
            vec![]
        };
        let mut selected = provider.selected(headers)?.unwrap();
        let record = persist(
            &store,
            prepared_for_test(&sid, payload, marks),
            Default::default(),
            Some(&mut selected),
        )?;
        Ok::<_, Error>((record, selected))
    };
    let ((_, first), _) = send(&headers, "initial", 1, None)?;
    let ask = first["source_dispatch"]["attempt_id"].as_str().unwrap();
    let resume = json!({"clarification":{"text":"initial","question":"how far?"},
        "pick_count":1,"read":{"path":"model.py","first_line":1,"last_line":2}});
    {
        let db = store.connection()?;
        let tx = db.unchecked_transaction()?;
        crate::message_source::pause_for_answer(
            &tx,
            &crate::store::attempt(&tx, ask)?,
            json!({
                "schema":CLARIFICATION_SCHEMA,"need":"source_question","provider_tool":"ask",
                "message_id":first["id"],"question":"how far?"
            }),
        )?;
        provider.config.lock().unwrap().as_ref().unwrap().suspend(
            &tx,
            &Question {
                session_id: sid.clone(),
                attempt_id: ask.into(),
                revision: 2,
                message_id: first["id"].as_i64().unwrap(),
                target: json!(["provider_source", base, commit]),
                resume: None,
            },
            resume.clone(),
        )?;
        tx.commit()?;
    }
    let action = |h: &HeaderMap, action: &str, rev: i64| {
        handle(
            State(store.clone()),
            Extension(provider.clone()),
            Path((sid.clone(), ask.into())),
            h.clone(),
            Bytes::from(json!({"action":action,"expected_input_revision":rev}).to_string()),
        )
    };
    let ((true, failed), _) = send(&headers, "answer", 2, Some(ask))? else {
        panic!()
    };
    assert!(send(&headers, "concurrent", 2, Some(ask)).is_err());
    let failed_id = failed["source_dispatch"]["attempt_id"].as_str().unwrap();
    store.finish(
        failed_id,
        FinishAttempt {
            input_revision: 3,
            outcome: Outcome::Failed,
        },
    )?;
    let status = store.session(&sid)?;
    assert_eq!(status["recoverable_question_id"], ask);
    assert_eq!(status["current_attempt_id"], failed_id);
    assert_eq!(status["input_revision"], 3);
    assert_eq!(
        action(&headers, "status", 3).await?.0["status"],
        "authorization_required"
    );
    assert!(send(&headers, "retry", 3, Some(ask)).is_err());
    assert_eq!(action(&headers, "authorize", 2).await?.0["status"], "stale");
    assert_eq!(action(&headers, "authorize", 3).await?.0["status"], "ready");
    headers = save("one")?;
    assert_eq!(
        action(&headers, "status", 3).await?.0["status"],
        "authorization_required"
    );
    assert_eq!(send(&headers, "answer", 2, Some(ask))?.0, (false, failed));
    assert_eq!(action(&headers, "authorize", 3).await?.0["status"], "ready");
    let ((true, retry), selected) = send(&headers, "corrected", 3, Some(ask))? else {
        panic!()
    };
    let saved = selected.answer.unwrap();
    assert_eq!(saved.resume, Some(resume));
    assert_eq!(saved.revision, 3);
    assert_eq!(retry["attachments"], json!([mark]));
    assert_eq!(retry["source_dispatch"]["recovered_question_revision"], 2);
    assert_eq!(retry["source_dispatch"]["question_reauthorized"], true);
    let retry_id = retry["source_dispatch"]["attempt_id"].as_str().unwrap();
    store.finish(
        retry_id,
        FinishAttempt {
            input_revision: 4,
            outcome: Outcome::Failed,
        },
    )?;
    assert_eq!(action(&headers, "authorize", 3).await?.0["status"], "stale");
    assert_eq!(
        action(&headers, "status", 4).await?.0["status"],
        "authorization_required"
    );
    save("two")?;
    let back = save("one")?;
    assert_eq!(action(&back, "authorize", 4).await?.0["status"], "stale");
    assert!(store.session(&sid)?["recoverable_question_id"].is_null());
    Ok(())
}
