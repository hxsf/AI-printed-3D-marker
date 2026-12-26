//! Settings-bound, at-most-once selected-CAD proposals. SQLite is authoritative
//! even when a previous process died between writing stdin and seeing a reply.
use super::{Provider, Selection, decide, transport_message};
use crate::{
    api::pcb_trial,
    conversation::submission_conflict,
    snapshot::hash,
    store::{Error, Result, Store},
};
use axum::http::HeaderMap;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde_json::{Value, json};

pub(crate) const MODE: &str = "responses-v1";

fn changed() -> Error {
    Error::new(
        409,
        "provider_changed",
        "模型设置已更改或已重启，请重新确认设置并发起新提交。",
    )
}

fn error(outcome: &str) -> Error {
    match outcome {
        "changed" => changed(),
        "stale" => pcb_trial::stale(),
        "unavailable" => pcb_trial::unavailable(),
        "invalid" => pcb_trial::agent::invalid(),
        "unsupported" => pcb_trial::agent::unsupported(),
        "denied" | "authentication" | "format" | "refused" | "limit" | "incomplete" => {
            Error::new(422, "selected_provider_failed", transport_message(outcome))
        }
        "timeout" | "network" => Error::new(
            409,
            "selected_provider_uncertain",
            format!(
                "{}。服务端是否执行未知，不会自动重试。",
                transport_message(outcome)
            ),
        ),
        _ => Error::new(
            409,
            "selected_provider_uncertain",
            "上次选区提案的执行结果未知，不会自动重新请求。",
        ),
    }
}

impl Provider {
    pub(crate) fn trial_enabled(&self) -> bool {
        self.selected_only && self.access.is_some()
    }

    // A retained file needs local authorization, even when no model has
    // been configured in this process. Never construct a model selection.
    pub(crate) fn authorize_native(&self, headers: &HeaderMap) -> Result<()> {
        if !self.trial_enabled() {
            return Err(Error::missing());
        }
        self.authorize(headers)
    }

    pub(crate) fn for_trial(&self, headers: &HeaderMap) -> Result<Selection> {
        if !self.selected_only
            || headers.get_all("x-selected-agent").iter().count() != 1
            || headers["x-selected-agent"] != MODE
        {
            return Err(pcb_trial::agent::disabled());
        }
        self.authorize(headers)?;
        if self.config.lock().unwrap().is_none() {
            return Err(Error::new(
                403,
                "provider_off",
                "尚未配置选区模型，请先保存模型设置。",
            ));
        }
        self.selected(headers)?.ok_or_else(changed)
    }
}

pub(crate) fn trace(submission: &str, request: &str, stage: &str, outcome: &str) {
    eprintln!(
        "selected-agent {}",
        json!({"submission_id":submission,"request_id":request,
        "stage":stage,"outcome":outcome,"calls":1,"mode":MODE})
    );
}

// A saved receipt is read before this check, independent of credentials.
// A failed or interrupted Send also has a stable result across restarts.
pub(crate) fn previous(conn: &Connection, sid: &str, submission: &str, digest: &str) -> Result<()> {
    let row: Option<(String, String, String)> = conn
        .query_row(
            "SELECT request_sha256,request_id,outcome FROM selected_provider_calls
         WHERE session_id=?1 AND submission_id=?2",
            params![sid, submission],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?;
    if let Some((saved, request, outcome)) = row {
        if saved != digest {
            return Err(submission_conflict());
        }
        let err = error(&outcome);
        trace(submission, &request, "replay", err.code);
        return Err(err);
    }
    Ok(())
}

pub(crate) fn check_question(
    conn: &Connection,
    sid: &str,
    reply: Option<&str>,
    generation: Option<&str>,
) -> Result<()> {
    if let Some(request) = reply {
        let saved: Option<String> = conn
            .query_row(
                "SELECT generation_sha256 FROM selected_provider_calls
             WHERE session_id=?1 AND request_id=?2 AND outcome='committed'",
                params![sid, request],
                |r| r.get(0),
            )
            .optional()?;
        if saved.as_deref() != generation {
            return Err(changed());
        }
    }
    Ok(())
}

impl Selection {
    pub(crate) fn generation(&self) -> String {
        hash(self.version.as_bytes())
    }

    fn current(&self) -> Result<std::sync::MutexGuard<'_, Option<super::Config>>> {
        let config = self.config.lock().unwrap();
        if config.as_ref().is_none_or(|c| c.version != self.version) {
            return Err(changed());
        }
        Ok(config)
    }
}

pub(crate) struct Call {
    selection: Selection,
    sid: String,
    submission: String,
    request: String,
    digest: String,
}

impl Call {
    pub(crate) fn new(
        selection: Selection,
        sid: &str,
        submission: &str,
        request: &str,
        digest: &str,
    ) -> Self {
        Self {
            selection,
            sid: sid.into(),
            submission: submission.into(),
            request: request.into(),
            digest: digest.into(),
        }
    }

    pub(crate) fn submission(&self) -> &str {
        &self.submission
    }

    pub(crate) fn reserve(&self, tx: Transaction<'_>, reply: Option<&str>) -> Result<()> {
        previous(&tx, &self.sid, &self.submission, &self.digest)?;
        check_question(&tx, &self.sid, reply, Some(&self.selection.generation()))?;
        // Global order is writer first, settings second, just like dispatch.
        let _generation = self.selection.current()?;
        let inserted = tx.execute(
             "INSERT INTO selected_provider_calls
             (session_id,submission_id,request_sha256,request_id,generation_sha256,preceding_message_id)
             SELECT ?1,?2,?3,?4,?5,COALESCE((SELECT max(id) FROM conversation_messages WHERE session_id=?1),0)
             WHERE NOT EXISTS(SELECT 1 FROM conversation_messages WHERE session_id=?1 AND submission_id=?2)",
             params![self.sid,self.submission,self.digest,self.request,self.selection.generation()],
        )?;
        if inserted != 1 {
            return Err(submission_conflict());
        }
        tx.commit()?;
        Ok(())
    }

    pub(crate) fn commit(&self, tx: Transaction<'_>, message: i64) -> Result<()> {
        let _generation = self.selection.current()?;
        let n = tx.execute(
            "UPDATE selected_provider_calls SET outcome='committed'
             WHERE session_id=?1 AND submission_id=?2 AND request_id=?3
             AND request_sha256=?4 AND generation_sha256=?5 AND outcome='reserved'
             AND preceding_message_id=COALESCE((SELECT max(id) FROM conversation_messages
                 WHERE session_id=?1 AND id<?6),0)
             AND EXISTS(SELECT 1 FROM pcb_trials t JOIN conversation_messages m ON m.id=t.message_id
                 WHERE t.request_id=?3 AND t.message_id=?6 AND m.session_id=?1
                   AND m.submission_id=?2 AND m.request_sha256=?4)",
            params![
                self.sid,
                self.submission,
                self.request,
                self.digest,
                self.selection.generation(),
                message
            ],
        )?;
        if n != 1 {
            return Err(pcb_trial::stale());
        }
        tx.commit()?;
        Ok(())
    }

    pub(crate) fn verify_generation(&self) -> Result<()> {
        self.selection.current().map(drop)
    }

    // The transaction owns the writer lock. Keep the settings generation
    // pinned through durability and the nonblocking socket enqueue only.
    pub(crate) fn handoff_create<T>(
        &self,
        tx: Transaction<'_>,
        project: &str,
        specification: &str,
        enqueue: impl FnOnce() -> Result<T>,
    ) -> Result<T> {
        let _generation = self.selection.current()?;
        let reserved: bool = tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM selected_provider_calls c
               JOIN selected_imports r ON r.session_id=c.session_id AND r.request_id=c.request_id
               AND r.submission_id=c.submission_id AND r.project_id=?6
               AND r.input_sha256=?7 AND r.state='pending'
             WHERE c.session_id=?1 AND c.submission_id=?2 AND c.request_id=?3
               AND c.request_sha256=?4 AND c.generation_sha256=?5 AND c.outcome='reserved'
               AND c.preceding_message_id=coalesce((SELECT max(id) FROM conversation_messages
                    WHERE session_id=?1),0))",
            params![
                self.sid,
                self.submission,
                self.request,
                self.digest,
                self.selection.generation(),
                project,
                specification
            ],
            |r| r.get(0),
        )?;
        if !reserved {
            return Err(pcb_trial::stale());
        }
        tx.commit()?;
        enqueue()
    }

    // Creation is a source receipt, never a pcb_trial. A ready receipt must
    // point to the very registration and attempt installed by this writer.
    pub(crate) fn commit_create(
        &self,
        tx: Transaction<'_>,
        message: i64,
        project: &str,
        action: &str,
        publish: impl FnOnce() -> Result<()>,
    ) -> Result<()> {
        let _generation = self.selection.current()?;
        let n = tx.execute(
            "UPDATE selected_provider_calls SET outcome='committed'
             WHERE session_id=?1 AND submission_id=?2 AND request_id=?3
             AND request_sha256=?4 AND generation_sha256=?5 AND outcome='reserved'
             AND preceding_message_id=coalesce((SELECT max(id) FROM conversation_messages
                 WHERE session_id=?1 AND id<?6),0)
             AND EXISTS(SELECT 1 FROM conversation_messages m
                JOIN conversation_source_inputs i ON i.message_id=m.id
                WHERE m.id=?6 AND m.session_id=?1 AND m.submission_id=?2
                AND m.request_sha256=?4 AND m.attachments='[]'
                AND NOT EXISTS(SELECT 1 FROM pcb_trials WHERE message_id=m.id)
                AND NOT EXISTS(SELECT 1 FROM conversation_files f
                   WHERE f.session_id=m.session_id AND f.submission_id=m.submission_id)
                AND i.context=?9
                AND json_extract(i.outcome,'$.status')='pocket_create'
                AND json_extract(i.outcome,'$.request_id')=?3
                AND json_extract(i.outcome,'$.project_id')=?7
                AND json_extract(i.outcome,'$.action')=?8
                AND ((?8='ask' AND i.attempt_id IS NULL
                     AND json_array_length(i.outcome,'$.missing') BETWEEN 1 AND 6)
                  OR (?8='ready' AND i.attempt_id=json_extract(i.outcome,'$.attempt_id')
                     AND EXISTS(SELECT 1 FROM selected_imports r
                       JOIN previews p ON p.id=r.root_id AND p.session_id=r.session_id
                       WHERE r.session_id=?1 AND r.project_id=?7 AND r.request_id=?3
                       AND r.submission_id=?2 AND r.state='ready' AND p.attempt_id=i.attempt_id
                       AND r.root_id=json_extract(i.outcome,'$.selected_root.preview_id')
                       AND r.input_sha256=json_extract(i.outcome,'$.selected_root.input_sha256')
                       AND json_extract(r.registration,'$.receipt.selected_root')=
                           json_extract(i.outcome,'$.selected_root')))))",
            params![
                self.sid,
                self.submission,
                self.request,
                self.digest,
                self.selection.generation(),
                message,
                project,
                action,
                serde_json::to_string(&pcb_trial::create::blank_context())?
            ],
        )?;
        if n != 1 {
            return Err(pcb_trial::stale());
        }
        publish()?;
        tx.commit()?;
        Ok(())
    }

    fn payload(&self, selected: &Value) -> Result<Vec<u8>> {
        let state = self.selection.current()?;
        let config = state.as_ref().ok_or_else(changed)?;
        Ok(serde_json::to_vec(&json!({
            "base":config.base, "model":config.model, "key":config.key,
            "selected_cad":selected,
        }))?)
    }

    pub(crate) async fn propose(
        &self,
        selected: &Value,
    ) -> std::result::Result<Vec<u8>, &'static str> {
        #[cfg(test)]
        if let Some(peer) = tests::CREATE_PEER.get()
            && selected["instructions"] == pcb_trial::create::KIND
        {
            return self
                .propose_with(selected, |wire| tests::create_reply(peer, wire))
                .await;
        }
        self.propose_with(selected, decide).await
    }

    // The production call site passes only the isolated HTTPS client. Tests
    // can pause this one invocation without process-wide switches.
    async fn propose_with<F>(
        &self,
        selected: &Value,
        send: impl FnOnce(Vec<u8>) -> F,
    ) -> std::result::Result<Vec<u8>, &'static str>
    where
        F: std::future::Future<Output = std::result::Result<Vec<u8>, &'static str>>,
    {
        let payload = self.payload(selected).map_err(|_| "changed")?;
        trace(
            &self.submission,
            &self.request,
            "provider_attempt",
            "started",
        );
        // The child receives settings only on its private stdin. No lock,
        // transaction or statement survives the transport await.
        let raw = send(payload)
            .await
            .map_err(|kind| if kind == "start" { "unknown" } else { kind });
        self.selection.current().map_err(|_| "changed").map(drop)?;
        raw
    }

    pub(crate) fn decision(&self, outcome: &str) {
        trace(&self.submission, &self.request, "decide", outcome);
    }

    pub(crate) fn fail(&self, store: &Store, outcome: &str) -> Result<Error> {
        let conn = store.connection()?;
        let n = conn.execute(
            "UPDATE selected_provider_calls SET outcome=?1
             WHERE session_id=?2 AND submission_id=?3 AND request_id=?4 AND outcome='reserved'",
            params![outcome, self.sid, self.submission, self.request],
        )?;
        let err = error(if n == 1 { outcome } else { "unknown" });
        trace(&self.submission, &self.request, "failure", err.code);
        Ok(err)
    }

    pub(crate) fn admission_failed(&self, store: &Store, err: Error) -> Result<Error> {
        self.fail(
            store,
            match err.code {
                "provider_changed" => "changed",
                "pcb_trial_unavailable" => "unavailable",
                "stale_selection" | "project_busy" | "invalid_reference" | "not_found" => "stale",
                _ => "unknown",
            },
        )
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use crate::provider::settings;
    use axum::{Extension, http::HeaderValue};
    use std::sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    };
    use uuid::Uuid;

    // The isolated test router uses the same reservation and proposal path.
    // Only the public observation crosses to its local, synthetic peer.
    pub(crate) static CREATE_PEER: std::sync::OnceLock<std::path::PathBuf> =
        std::sync::OnceLock::new();
    pub(super) async fn create_reply(
        peer: &std::path::Path,
        wire: Vec<u8>,
    ) -> std::result::Result<Vec<u8>, &'static str> {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let private: Value = serde_json::from_slice(&wire).unwrap();
        assert!(
            private["base"]
                .as_str()
                .unwrap()
                .starts_with("https://127.0.0.1:")
        );
        assert_eq!(private["model"], "demo");
        assert!(matches!(
            private["key"].as_str(),
            Some("fixture-only" | "fixture-B")
        ));
        let mut socket = tokio::net::UnixStream::connect(peer).await.unwrap();
        socket
            .write_all(&serde_json::to_vec(&private["selected_cad"]).unwrap())
            .await
            .unwrap();
        socket.shutdown().await.unwrap();
        let mut raw = Vec::new();
        socket.take(4097).read_to_end(&mut raw).await.unwrap();
        if raw.is_empty() {
            Err("network")
        } else {
            Ok(raw)
        }
    }

    // Do not open a real operator's access file. Exercise the production
    // settings handler and version selection with process-local test data.
    pub(crate) fn dedicated() -> (Provider, HeaderMap) {
        let token = Uuid::new_v4().to_string();
        let mut h = HeaderMap::new();
        h.insert("x-workbench-access", token.parse().unwrap());
        h.insert("x-selected-agent", HeaderValue::from_static(MODE));
        (
            Provider {
                access: Some(hash(token.as_bytes())),
                config: Default::default(),
                selected_only: true,
                managed_source: false,
            },
            h,
        )
    }

    pub(crate) async fn configure(p: &Provider, headers: &mut HeaderMap, name: Option<&str>) {
        let input = match name {
            Some(n) => json!({"action":"save","base":format!("https://127.0.0.1/{n}/v1"),
                "key":format!("only-for-{n}"),"model":"synthetic"}),
            None => json!({"action":"clear"}),
        };
        let result = settings(
            Extension(p.clone()),
            headers.clone(),
            input.to_string().into(),
        )
        .await
        .unwrap()
        .0;
        assert_eq!(result["selected_only"], true);
        assert!(result.get("key").is_none());
        if name.is_some() {
            headers.insert(
                "x-provider-version",
                result["version"].as_str().unwrap().parse().unwrap(),
            );
        } else {
            assert_eq!(result, json!({"selected_only":true,"configured":false}));
        }
    }

    pub(crate) async fn ask(call: &Call, input: &Value, endpoints: &mut Vec<String>) -> Vec<u8> {
        call.propose_with(input, |wire| async move {
            let private: Value = serde_json::from_slice(&wire).unwrap();
            assert_eq!(private["selected_cad"], *input);
            endpoints.push(private["base"].as_str().unwrap().to_owned());
            Ok(br#"{"decision":{"kind":"ask","missing":["operand_mm"]}}"#.to_vec())
        })
        .await
        .unwrap()
    }

    fn new_call(p: &Provider, h: &HeaderMap, sid: &str, id: &str, digest: &str) -> Call {
        Call::new(
            p.for_trial(h).unwrap(),
            sid,
            id,
            &Uuid::new_v4().to_string(),
            digest,
        )
    }

    fn reserve(store: &Store, call: &Call) -> Result<()> {
        let mut db = store.connection()?;
        let tx = db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        call.reserve(tx, None)
    }

    #[tokio::test]
    async fn selected_rotation_during_a_paused_call_and_cold_unresolved_retries() {
        let dir = tempfile::tempdir().unwrap();
        let store = Store::open(dir.path().into()).unwrap();
        let sid = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        let id = Uuid::new_v4().to_string();
        let digest = hash(b"frozen message A");
        let (p, mut headers) = dedicated();
        configure(&p, &mut headers, Some("a")).await;
        let a = new_call(&p, &headers, &sid, &id, &digest);
        reserve(&store, &a).unwrap();
        let hits = Arc::new(AtomicUsize::new(0));
        let observed = hits.clone();
        let (started, waiting) = tokio::sync::oneshot::channel();
        let (release, proceed) = tokio::sync::oneshot::channel();
        let running = tokio::spawn(async move {
            let raw = a
                .propose_with(
                    &json!({"input":{"schema":"selected-cad-input/v1"}}),
                    |wire| async move {
                        let private: Value = serde_json::from_slice(&wire).unwrap();
                        assert_eq!(private.as_object().unwrap().len(), 4);
                        assert_eq!(private["base"], "https://127.0.0.1/a/v1");
                        assert!(private.get("input").is_none());
                        assert!(private.get("selected_cad").is_some());
                        observed.fetch_add(1, Ordering::SeqCst);
                        started.send(()).unwrap();
                        proceed.await.unwrap();
                        Ok(br#"{"decision":{"kind":"ask","missing":["operand_mm"]}}"#.to_vec())
                    },
                )
                .await;
            (a, raw)
        });
        waiting.await.unwrap();
        // An independent connection sees the fence even before any reply.
        let other = Store::open(dir.path().into()).unwrap();
        let same = new_call(&p, &headers, &sid, &id, &digest);
        assert_eq!(
            reserve(&other, &same).unwrap_err().code,
            "selected_provider_uncertain"
        );
        let different = new_call(&p, &headers, &sid, &id, &hash(b"changed body"));
        assert_eq!(
            reserve(&other, &different).unwrap_err().code,
            "submission_conflict"
        );
        let old = headers.clone();
        configure(&p, &mut headers, Some("b")).await;
        assert_eq!(p.for_trial(&old).err().unwrap().code, "provider_changed");
        release.send(()).unwrap();
        let (a, outcome) = running.await.unwrap();
        let reason = outcome.unwrap_err();
        assert_eq!(reason, "changed");
        assert_eq!(a.fail(&store, reason).unwrap().code, "provider_changed");
        assert_eq!(
            reserve(&other, &new_call(&p, &headers, &sid, &id, &digest))
                .unwrap_err()
                .code,
            "provider_changed"
        );
        let abandoned = Uuid::new_v4().to_string();
        let b = new_call(&p, &headers, &sid, &abandoned, &digest);
        reserve(&other, &b).unwrap();
        drop(b);
        drop(other);
        drop(store);
        let reopened = Store::open(dir.path().into()).unwrap();
        let cold = new_call(&p, &headers, &sid, &abandoned, &digest);
        assert_eq!(
            reserve(&reopened, &cold).unwrap_err().code,
            "selected_provider_uncertain"
        );
        assert_eq!(hits.load(Ordering::SeqCst), 1);
        let db = reopened.connection().unwrap();
        for table in ["conversation_messages", "pcb_trials", "remote_worker_jobs"] {
            let count: i64 = db
                .query_row(&format!("SELECT count(*) FROM {table}"), [], |r| r.get(0))
                .unwrap();
            assert_eq!(count, 0);
        }
        assert!(
            db.execute("DELETE FROM selected_provider_calls", [])
                .is_err()
        );
        assert!(
            db.execute("UPDATE selected_provider_calls SET outcome='reserved'", [])
                .is_err()
        );
    }

    #[test]
    fn selected_native_access_needs_only_the_dedicated_workbench_secret() {
        let (mut provider, mut headers) = dedicated();
        headers.remove("x-selected-agent");
        assert!(provider.authorize_native(&headers).is_ok());
        assert!(provider.for_trial(&headers).is_err());
        let mut duplicate = headers.clone();
        duplicate.append("x-workbench-access", headers["x-workbench-access"].clone());
        assert_eq!(
            provider.authorize_native(&duplicate).unwrap_err().status,
            403
        );
        provider.selected_only = false;
        assert_eq!(provider.authorize_native(&headers).unwrap_err().status, 404);
        provider.selected_only = true;
        provider.access = None;
        assert_eq!(provider.authorize_native(&headers).unwrap_err().status, 404);
    }

    #[tokio::test]
    async fn selected_authorization_and_stable_transport_errors() {
        let (p, mut h) = dedicated();
        configure(&p, &mut h, Some("a")).await;
        for (header, code) in [
            ("x-selected-agent", "selected_agent_unavailable"),
            ("x-workbench-access", "provider_locked"),
            ("x-provider-version", "provider_changed"),
        ] {
            let mut missing = h.clone();
            missing.remove(header);
            assert_eq!(p.for_trial(&missing).err().unwrap().code, code);
            let mut duplicate = h.clone();
            duplicate.append(header, h[header].clone());
            assert_eq!(p.for_trial(&duplicate).err().unwrap().code, code);
        }
        let dir = tempfile::tempdir().unwrap();
        let store = Store::open(dir.path().into()).unwrap();
        let sid = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        for tag in [
            "network",
            "timeout",
            "denied",
            "authentication",
            "format",
            "limit",
            "refused",
            "incomplete",
            "unknown",
            "invalid",
            "unsupported",
            "stale",
        ] {
            let id = Uuid::new_v4().to_string();
            let digest = hash(tag.as_bytes());
            let a = new_call(&p, &h, &sid, &id, &digest);
            reserve(&store, &a).unwrap();
            let first = a.fail(&store, tag).unwrap();
            let replay = reserve(&store, &new_call(&p, &h, &sid, &id, &digest)).unwrap_err();
            assert_eq!(
                (first.status, first.code, first.message),
                (replay.status, replay.code, replay.message)
            );
        }
        let current = p.for_trial(&h).unwrap();
        configure(&p, &mut h, None).await;
        assert_eq!(p.for_trial(&h).err().unwrap().code, "provider_off");
        assert!(current.current().is_err());
    }
}
