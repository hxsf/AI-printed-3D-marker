//! A blank project's prior messages may only be independently reproducible
//! creation questions. File import retains its stricter zero-message gate.
use super::{
    Host, Result, Target, Turn, Work, blank_context,
    evidence::{Dimensions, Inquiry},
    import, projects, stale, unavailable,
};
use crate::{
    conversation::{create_digest, existing, submission_conflict},
    provider::selected::Call,
    store::Store,
};
use rusqlite::{Connection, Transaction, TransactionBehavior, params};
use serde_json::{Value, json};
use uuid::Uuid;

struct Question {
    id: i64,
    request: String,
    generation: String,
    dimensions: Dimensions,
}

fn prior(conn: &Connection, project: &str, sid: &str) -> Result<Option<Question>> {
    // LEFT JOIN deliberately: an ordinary message or an incomplete receipt
    // must disqualify the session, never disappear from this walk.
    let mut stmt = conn.prepare(
        "SELECT m.id,m.submission_id,m.text,m.request_sha256,i.outcome,
                c.request_id,c.generation_sha256,c.preceding_message_id
         FROM conversation_messages m
         LEFT JOIN conversation_source_inputs i ON i.message_id=m.id AND i.attempt_id IS NULL
             AND m.attachments='[]' AND i.context=?2
             AND NOT EXISTS(SELECT 1 FROM pcb_trials t WHERE t.message_id=m.id)
             AND NOT EXISTS(SELECT 1 FROM conversation_files f
                 WHERE f.session_id=m.session_id AND f.submission_id=m.submission_id)
         LEFT JOIN selected_provider_calls c ON c.session_id=m.session_id
             AND c.submission_id=m.submission_id AND c.request_sha256=m.request_sha256
             AND c.outcome='committed'
         WHERE m.session_id=?1 ORDER BY m.id",
    )?;
    let mut rows = stmt.query(params![sid, serde_json::to_string(&blank_context())?])?;
    let mut last: Option<Question> = None;
    while let Some(row) = rows.next()? {
        let text: String = row.get(2)?;
        let submission: String = row.get(1)?;
        let receipt = row.get::<_, Option<String>>(4)?.ok_or_else(stale)?;
        let request = row.get::<_, Option<String>>(5)?.ok_or_else(stale)?;
        let generation: String = row.get(6)?;
        if !super::canonical(&request)
            || !super::canonical(&submission)
            || row.get::<_, i64>(7)? != last.as_ref().map_or(0, |q| q.id)
        {
            return Err(stale());
        }
        let value = super::bridge::evidence(receipt.as_bytes()).map_err(|_| stale())?;
        let target = Target {
            project_id: project.into(),
            reply_to: value["reply_to"].as_str().map(str::to_owned),
        };
        let known = match &target.reply_to {
            Some(h) => Some(
                last.as_ref()
                    .filter(|q| q.request == *h && q.generation == generation)
                    .ok_or_else(stale)?
                    .dimensions,
            ),
            None => None,
        };
        let dimensions = Dimensions::parse(&text, known).map_err(|_| stale())?;
        if create_digest(&submission, &text, &target)? != row.get::<_, String>(3)?
            || dimensions.ask(&request, &target)? != value
        {
            return Err(stale());
        }
        last = Some(Question {
            id: row.get(0)?,
            request,
            generation,
            dimensions,
        });
    }
    Ok(last)
}

pub(in crate::api::pcb_trial) fn eligible(
    conn: &Connection,
    project: &str,
    sid: &str,
) -> Result<bool> {
    if !import::blank(conn, project, sid)? {
        return Ok(false);
    }
    match prior(conn, project, sid) {
        Ok(_) => Ok(true),
        Err(e) if e.code == "stale_selection" => Ok(false),
        Err(e) => Err(e),
    }
}

impl Turn {
    fn observe(&self, store: &Store, conn: &Connection, pending: bool) -> Result<Inquiry> {
        let project = &self.target.project_id;
        if !import::blank(conn, project, &self.sid)?
            || (!pending && import::occupied(conn, &self.sid)?)
        {
            return Err(stale());
        }
        if !pending && conn.query_row(
            "SELECT EXISTS(SELECT 1 FROM selected_imports WHERE session_id=?1 AND submission_id=?2)",
            params![self.sid, self.submission],
            |r| r.get::<_, bool>(0),
        )? {
            return Err(submission_conflict());
        }
        projects::admit_writer(store, conn, &self.sid, false)?;
        let previous = prior(conn, project, &self.sid)?;
        let known = match &self.target.reply_to {
            Some(id) => Some(
                previous
                    .filter(|q| q.request == *id)
                    .ok_or_else(stale)?
                    .dimensions,
            ),
            None => None,
        };
        Inquiry::new(&self.text, known)
    }
}

impl Work {
    pub(super) fn reserve(store: &Store, turn: Turn, selection: super::Selection) -> Result<Self> {
        let mut db = store.connection()?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let inquiry = turn.observe(store, &tx, false)?;
        let request = Uuid::new_v4().to_string();
        let call = Call::new(
            selection,
            &turn.sid,
            &turn.submission,
            &request,
            &turn.digest,
        );
        call.reserve(tx, turn.target.reply_to.as_deref())?;
        Ok(Self {
            turn,
            request,
            inquiry,
            call,
        })
    }

    // Repeat the full observation at both boundaries. No SQL or settings
    // guard survives proposal, native construction or snapshot validation.
    fn check(&self, store: &Store, conn: &Connection, host: &Host, pending: bool) -> Result<()> {
        if !host.available() {
            return Err(unavailable());
        }
        if self.turn.observe(store, conn, pending)? != self.inquiry {
            return Err(stale());
        }
        Ok(())
    }

    fn commit(
        &self,
        tx: Transaction<'_>,
        outcome: Value,
        publish: impl FnOnce() -> Result<()>,
    ) -> Result<Value> {
        let t = &self.turn;
        tx.execute(
            "INSERT INTO conversation_messages(session_id,submission_id,request_sha256,text,attachments)
             VALUES (?1,?2,?3,?4,'[]')",
            params![t.sid, t.submission, t.digest, t.text],
        )?;
        let id = tx.last_insert_rowid();
        tx.execute(
            "INSERT INTO conversation_source_inputs(message_id,context,outcome,attempt_id)
            VALUES (?1,?2,?3,?4)",
            params![
                id,
                serde_json::to_string(&blank_context())?,
                outcome.to_string(),
                outcome["attempt_id"].as_str()
            ],
        )?;
        let record = existing(&tx, &t.sid, &t.submission, &t.digest)?.ok_or_else(stale)?;
        t.target.verify_record(&record, &t.text)?;
        if record["id"] != id || record["source_dispatch"] != outcome {
            return Err(stale());
        }
        self.call.commit_create(
            tx,
            id,
            &t.target.project_id,
            outcome["action"].as_str().ok_or_else(stale)?,
            publish,
        )?;
        Ok(record)
    }

    pub(super) fn ask(&self, store: &Store, host: &Host) -> Result<Value> {
        let mut db = store.connection()?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        self.check(store, &tx, host, false)?;
        self.commit(
            tx,
            self.inquiry
                .dimensions
                .ask(&self.request, &self.turn.target)?,
            || Ok(()),
        )
    }

    pub(super) fn enqueue(
        &self,
        store: &Store,
        host: &Host,
        ticket: &import::Ticket,
        raw: Vec<u8>,
    ) -> Result<tokio::sync::oneshot::Receiver<Vec<u8>>> {
        let channel = host.bridge.as_ref().ok_or_else(unavailable)?;
        let mut db = store.connection()?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        self.check(store, &tx, host, false)?;
        ticket.insert(&tx)?;
        self.call
            .handoff_create(tx, &self.turn.target.project_id, &ticket.digest, || {
                channel.enqueue_root(raw)
            })
    }

    pub(super) fn finish(
        &self,
        store: &Store,
        host: &Host,
        ticket: &import::Ticket,
        root: import::PreparedRoot,
    ) -> Result<Value> {
        let channel = host.bridge.as_ref().ok_or_else(unavailable)?;
        let mut db = store.connection()?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        self.check(store, &tx, host, true)?;
        self.call.verify_generation()?;
        let (preview, receipt) = ticket.archive(store, &tx, root, true)?;
        let outcome = json!({
            "status": "pocket_create", "action": "ready", "request_id": self.request,
            "project_id": self.turn.target.project_id, "reply_to": self.turn.target.reply_to,
            "attempt_id": preview["attempt_id"], "selected_root": receipt["selected_root"],
        });
        self.commit(tx, outcome, || {
            if !channel.available() {
                return Err(unavailable());
            }
            channel
                .loaded
                .set(preview["id"].as_str().ok_or_else(stale)?.to_owned())
                .map_err(|_| stale())
        })
    }
}
