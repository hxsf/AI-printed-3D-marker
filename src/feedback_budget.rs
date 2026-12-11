//! Logical persistent feedback bytes, not SQLite page/WAL or filesystem usage.
//! Every guard reads real rows inside the caller's IMMEDIATE write transaction.
use crate::store::{Error, Result};
use rusqlite::{Connection, params};
use std::collections::BTreeSet;

pub(crate) const DEFAULT_LIMIT: u64 = 64 * 1024 * 1024;
const ROW_ALLOWANCE: u64 = 1024;
const INTEGER_BYTES: u64 = 8;
const ACCOUNTING_VERSION: i64 = 1;
type Columns = &'static [(&'static str, &'static str)];

const TABLES: &[(&str, Columns)] = &[
    (
        "feedback_actions",
        &[
            ("sequence", "INTEGER"),
            ("session_id", "TEXT"),
            ("submission_id", "TEXT"),
            ("request_sha256", "TEXT"),
            ("record", "TEXT"),
            ("byte_length", "INTEGER"),
        ],
    ),
    (
        "feedback_action_stats",
        &[
            ("session_id", "TEXT"),
            ("evicted_count", "INTEGER"),
            ("evicted_bytes", "INTEGER"),
        ],
    ),
    (
        "feedback_snapshots",
        &[
            ("id", "TEXT"),
            ("session_id", "TEXT"),
            ("submission_id", "TEXT"),
            ("request_sha256", "TEXT"),
            ("manifest", "TEXT"),
            ("archive", "BLOB"),
            ("archive_sha256", "TEXT"),
        ],
    ),
    (
        "feedback_captures",
        &[
            ("id", "TEXT"),
            ("session_id", "TEXT"),
            ("submission_id", "TEXT"),
            ("request_sha256", "TEXT"),
            ("manifest", "TEXT"),
            ("manifest_sha256", "TEXT"),
        ],
    ),
    (
        "feedback_capture_files",
        &[
            ("capture_id", "TEXT"),
            ("name", "TEXT"),
            ("content", "BLOB"),
            ("sha256", "TEXT"),
            ("media_type", "TEXT"),
        ],
    ),
    (
        "feedback_images",
        &[
            ("id", "TEXT"),
            ("capture_id", "TEXT"),
            ("submission_id", "TEXT"),
            ("request_sha256", "TEXT"),
            ("alt", "TEXT"),
            ("content", "BLOB"),
            ("sha256", "TEXT"),
            ("media_type", "TEXT"),
            ("width", "INTEGER"),
            ("height", "INTEGER"),
        ],
    ),
    (
        "feedback_capture_discards",
        &[
            ("id", "TEXT"),
            ("session_id", "TEXT"),
            ("submission_id", "TEXT"),
            ("request_sha256", "TEXT"),
        ],
    ),
    (
        "feedback_budget_settings",
        &[
            ("id", "INTEGER"),
            ("max_bytes", "INTEGER"),
            ("accounting_version", "INTEGER"),
        ],
    ),
];

fn unavailable() -> Error {
    Error::new(
        503,
        "feedback_storage_unavailable",
        "Feedback storage accounting is unavailable; new feedback writes are disabled",
    )
}

fn valid_limit(limit: u64) -> Result<i64> {
    i64::try_from(limit).ok().filter(|v| *v > 0).ok_or_else(|| {
        Error::invalid("Feedback storage limit must be positive and at most i64::MAX bytes")
    })
}

fn table_schema(conn: &Connection, name: &str, expected: Columns) -> Result<()> {
    // Names are compile-time constants, never request input. table_xinfo also
    // exposes generated/hidden columns, which must not escape accounting.
    let mut statement = conn
        .prepare(&format!("PRAGMA main.table_xinfo('{name}')"))
        .map_err(|_| unavailable())?;
    let rows = statement
        .query_map([], |r| {
            Ok((
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, i64>(6)?,
            ))
        })
        .map_err(|_| unavailable())?
        .collect::<rusqlite::Result<Vec<_>>>()
        .map_err(|_| unavailable())?;
    if rows.len() != expected.len()
        || rows.iter().zip(expected).any(
            |((name, kind, hidden), (expected_name, expected_kind))| {
                name != expected_name || !kind.eq_ignore_ascii_case(expected_kind) || *hidden != 0
            },
        )
    {
        return Err(unavailable());
    }
    Ok(())
}

fn settings_schema(conn: &Connection) -> Result<()> {
    let (name, columns) = TABLES.last().unwrap();
    table_schema(conn, name, columns)
}

fn settings(conn: &Connection) -> Result<Option<u64>> {
    let mut statement = conn.prepare("SELECT id,max_bytes,accounting_version,typeof(id),typeof(max_bytes),typeof(accounting_version) FROM main.feedback_budget_settings LIMIT 2").map_err(|_|unavailable())?;
    let rows = statement
        .query_map([], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, i64>(1)?,
                r.get::<_, i64>(2)?,
                r.get::<_, String>(3)?,
                r.get::<_, String>(4)?,
                r.get::<_, String>(5)?,
            ))
        })
        .map_err(|_| unavailable())?
        .collect::<rusqlite::Result<Vec<_>>>()
        .map_err(|_| unavailable())?;
    match rows.as_slice() {
        [] => Ok(None),
        [(id, limit, version, a, b, c)]
            if *id == 1
                && *limit > 0
                && *version == ACCOUNTING_VERSION
                && [a, b, c].iter().all(|kind| kind.as_str() == "integer") =>
        {
            Ok(Some(*limit as u64))
        }
        _ => Err(unavailable()),
    }
}

/// Called in Store's schema transaction. Only a fresh/pre-v12 database may
/// initialize an empty policy row. Missing/corrupt v12 policy never resets to a
/// permissive default; omitted override preserves read access, not write access.
pub(crate) fn init(conn: &Connection, limit: Option<u64>, initialize: bool) -> Result<()> {
    if let Some(limit) = limit {
        valid_limit(limit)?;
    }
    let existing = settings_schema(conn).and_then(|()| settings(conn));
    match existing {
        Ok(Some(_)) => {
            if let Some(limit) = limit {
                conn.execute(
                    "UPDATE main.feedback_budget_settings SET max_bytes=?1 WHERE id=1",
                    [valid_limit(limit)?],
                )
                .map_err(|_| unavailable())?;
            }
            Ok(())
        }
        Ok(None) if initialize => {
            conn.execute("INSERT INTO main.feedback_budget_settings(id,max_bytes,accounting_version) VALUES (1,?1,?2)",params![valid_limit(limit.unwrap_or(DEFAULT_LIMIT))?,ACCOUNTING_VERSION]).map_err(|_|unavailable())?;
            Ok(())
        }
        _ if limit.is_none() => {
            eprintln!("Feedback storage budget unavailable; new feedback writes are disabled.");
            Ok(())
        }
        _ => Err(unavailable()),
    }
}

/// Prospective row charge uses exactly the same logical representation as usage:
/// UTF-8 text bytes + BLOB bytes + eight bytes per INTEGER + fixed row allowance.
pub(crate) fn row_bytes(text: &[&str], blobs: &[&[u8]], integer_count: usize) -> Result<u64> {
    let integers = u64::try_from(integer_count)
        .map_err(|_| unavailable())?
        .checked_mul(INTEGER_BYTES)
        .ok_or_else(unavailable)?;
    let mut total = ROW_ALLOWANCE
        .checked_add(integers)
        .ok_or_else(unavailable)?;
    for length in text
        .iter()
        .map(|v| v.len())
        .chain(blobs.iter().map(|v| v.len()))
    {
        total = total
            .checked_add(u64::try_from(length).map_err(|_| unavailable())?)
            .ok_or_else(unavailable)?;
    }
    Ok(total)
}

/// Returns (actual logical bytes, authoritative persisted limit). Metadata such
/// as feedback_actions.byte_length is itself charged, never trusted as a size.
pub(crate) fn usage(conn: &Connection) -> Result<(u64, u64)> {
    // CAST(TEXT AS BLOB) uses the database encoding. The accounting contract is
    // UTF-8; an unexpected legacy encoding must not silently undercount text.
    let encoding: String = conn
        .query_row("PRAGMA main.encoding", [], |r| r.get(0))
        .map_err(|_| unavailable())?;
    if !encoding.eq_ignore_ascii_case("UTF-8") {
        return Err(unavailable());
    }
    let mut statement = conn
        .prepare(
            "SELECT name FROM main.sqlite_schema WHERE type='table' AND lower(name) GLOB 'feedback_*'",
        )
        .map_err(|_| unavailable())?;
    let actual = statement
        .query_map([], |r| r.get::<_, String>(0))
        .map_err(|_| unavailable())?
        .collect::<rusqlite::Result<BTreeSet<_>>>()
        .map_err(|_| unavailable())?;
    let expected = TABLES
        .iter()
        .map(|(name, _)| name.to_string())
        .collect::<BTreeSet<_>>();
    if actual != expected {
        return Err(unavailable());
    }
    for (table, columns) in TABLES {
        table_schema(conn, table, columns)?;
    }
    let limit = settings(conn)?.ok_or_else(unavailable)?;
    let mut used = 0u64;
    for (table, columns) in TABLES {
        let wrong_types = columns
            .iter()
            .map(|(name, kind)| format!("typeof(\"{name}\")<>'{}'", kind.to_ascii_lowercase()))
            .collect::<Vec<_>>()
            .join(" OR ");
        let invalid: bool = conn
            .query_row(
                &format!("SELECT EXISTS(SELECT 1 FROM main.\"{table}\" WHERE {wrong_types})"),
                [],
                |r| r.get(0),
            )
            .map_err(|_| unavailable())?;
        if invalid {
            return Err(unavailable());
        }
        // Sum columns independently; do not let per-row SQL integer arithmetic
        // promote an overflow to floating-point and silently undercount it.
        let rows: i64 = conn
            .query_row(&format!("SELECT count(*) FROM main.\"{table}\""), [], |r| {
                r.get(0)
            })
            .map_err(|_| unavailable())?;
        let rows = u64::try_from(rows).map_err(|_| unavailable())?;
        used = used
            .checked_add(rows.checked_mul(ROW_ALLOWANCE).ok_or_else(unavailable)?)
            .ok_or_else(unavailable)?;
        for (name, kind) in *columns {
            let bytes = if *kind == "INTEGER" {
                rows.checked_mul(INTEGER_BYTES).ok_or_else(unavailable)?
            } else {
                let length: i64 = conn.query_row(&format!("SELECT coalesce(sum(length(CAST(\"{name}\" AS BLOB))),0) FROM main.\"{table}\""),[],|r|r.get(0)).map_err(|_|unavailable())?;
                u64::try_from(length).map_err(|_| unavailable())?
            };
            used = used.checked_add(bytes).ok_or_else(unavailable)?;
        }
    }
    Ok((used, limit))
}

/// Call after idempotent lookup, under the same IMMEDIATE transaction as all
/// intended writes. No cached counter or startup snapshot decides admission.
pub(crate) fn reserve(conn: &Connection, additional: u64) -> Result<()> {
    let (used, limit) = usage(conn)?;
    let requested = used.checked_add(additional).ok_or_else(unavailable)?;
    if requested > limit {
        return Err(Error::new(
            507,
            "feedback_storage_full",
            format!(
                "Feedback storage budget exhausted: {used} bytes used, {additional} additional bytes, {limit} byte limit"
            ),
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use rusqlite::TransactionBehavior;

    fn connection() -> Connection {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(include_str!("schema.sql")).unwrap();
        conn.execute(
            "INSERT INTO sessions(id,model_uid) VALUES ('s','budget-test-model')",
            [],
        )
        .unwrap();
        init(&conn, None, true).unwrap();
        conn
    }

    fn add_action(conn: &Connection, submission: &str, record: &str) {
        conn.execute("INSERT INTO feedback_actions(session_id,submission_id,request_sha256,record,byte_length) VALUES ('s',?1,'hash',?2,0)",params![submission,record]).unwrap();
    }

    fn draft(conn: &Connection, id: &str, discardable: bool) {
        let mut manifest = serde_json::json!({"id":id,"scope":{"session_id":"s"}});
        if discardable {
            manifest["discard_policy"] = serde_json::json!("explicit_unexported/v1");
        }
        conn.execute("INSERT INTO feedback_captures(id,session_id,submission_id,request_sha256,manifest,manifest_sha256) VALUES (?1,'s',?1,'request',?2,'digest')",params![id,manifest.to_string()]).unwrap();
        conn.execute("INSERT INTO feedback_capture_files(capture_id,name,content,sha256,media_type) VALUES (?1,'core.json',x'0001','digest','application/json')",[id]).unwrap();
        conn.execute("INSERT INTO feedback_images(id,capture_id,submission_id,request_sha256,alt,content,sha256,media_type,width,height) VALUES (?1,?1,'upload','request','synthetic',x'0002','digest','image/png',1,1)",[id]).unwrap();
    }

    #[test]
    fn discard_identity_is_charged_and_only_unlocks_its_new_draft() {
        let conn = connection();
        draft(&conn, "legacy", false);
        let legacy_used = usage(&conn).unwrap().0;
        draft(&conn, "new", true);
        let live_used = usage(&conn).unwrap().0;
        for sql in [
            "DELETE FROM feedback_captures WHERE id='new'",
            "DELETE FROM feedback_capture_files WHERE capture_id='new'",
            "DELETE FROM feedback_images WHERE capture_id='new'",
            "UPDATE feedback_captures SET manifest='{}' WHERE id='new'",
            "INSERT INTO feedback_capture_discards VALUES ('legacy','s','legacy','request')",
            "INSERT INTO feedback_capture_discards VALUES ('new','s','new','wrong')",
            "INSERT INTO feedback_capture_discards VALUES ('new','other','new','request')",
        ] {
            assert!(conn.execute(sql, []).is_err(), "{sql}");
        }
        assert_eq!(usage(&conn).unwrap().0, live_used);
        conn.execute(
            "INSERT INTO feedback_capture_discards VALUES ('new','s','new','request')",
            [],
        )
        .unwrap();
        let retained_charge = row_bytes(&["new", "s", "new", "request"], &[], 0).unwrap();
        assert_eq!(usage(&conn).unwrap().0, live_used + retained_charge);
        conn.execute_batch("DELETE FROM feedback_images WHERE capture_id='new'; DELETE FROM feedback_capture_files WHERE capture_id='new'; DELETE FROM feedback_captures WHERE id='new';").unwrap();
        assert_eq!(usage(&conn).unwrap().0, legacy_used + retained_charge);
        for sql in [
            "DELETE FROM feedback_capture_discards",
            "UPDATE feedback_capture_discards SET request_sha256='changed'",
            "DELETE FROM feedback_images WHERE capture_id='legacy'",
            "DELETE FROM feedback_capture_files WHERE capture_id='legacy'",
            "DELETE FROM feedback_captures WHERE id='legacy'",
            "INSERT INTO feedback_captures VALUES ('new','s','different','request','{}','digest')",
            "INSERT INTO feedback_captures VALUES ('different','s','new','request','{}','digest')",
        ] {
            assert!(conn.execute(sql, []).is_err(), "{sql}");
        }
        assert_eq!(usage(&conn).unwrap().0, legacy_used + retained_charge);
    }

    #[test]
    fn discarded_draft_sql_guards_reject_exports_and_unknown_associations() {
        for (manifest, allowed) in [
            (
                r#"{"schema":"workbench-feedback/v1","id":"export","scope":{"session_id":"s"}}"#,
                true,
            ),
            (
                r#"{"schema":"workbench-feedback/v1","id":"export","scope":{"session_id":"s"},"capture":{"id":"other"}}"#,
                true,
            ),
            (
                r#"{"schema":"workbench-feedback/v1","id":"export","scope":{"session_id":"s"},"capture":{"id":"new"}}"#,
                false,
            ),
            ("{", false),
            ("null", false),
            (
                r#"{"schema":"future-feedback/v2","id":"export","scope":{"session_id":"s"}}"#,
                false,
            ),
            (
                r#"{"schema":"workbench-feedback/v1","id":"export","scope":{"session_id":"s"},"capture":{}}"#,
                false,
            ),
        ] {
            let conn = connection();
            draft(&conn, "new", true);
            conn.execute("INSERT INTO feedback_snapshots VALUES ('export','s','export','request',?1,x'0003','digest')",[manifest]).unwrap();
            let result = conn.execute(
                "INSERT INTO feedback_capture_discards VALUES ('new','s','new','request')",
                [],
            );
            assert_eq!(result.is_ok(), allowed, "{manifest}");
            assert!(conn.execute("DELETE FROM feedback_snapshots", []).is_err());
            assert!(
                conn.execute("UPDATE feedback_snapshots SET manifest='{}'", [])
                    .is_err()
            );
        }
    }

    #[test]
    fn actual_unicode_blob_and_metadata_bytes_are_charged_not_declared_lengths() {
        let conn = connection();
        let initial = row_bytes(&[], &[], 3).unwrap();
        assert_eq!(usage(&conn).unwrap(), (initial, DEFAULT_LIMIT));
        add_action(&conn, "first", "界界");
        conn.execute("INSERT INTO feedback_action_stats(session_id,evicted_count,evicted_bytes) VALUES ('s',2,999999999)",[]).unwrap();
        conn.execute("INSERT INTO feedback_snapshots(id,session_id,submission_id,request_sha256,manifest,archive,archive_sha256) VALUES ('i','s','sub','request','界',?1,'digest')",[b"BLOB DATA".as_slice()]).unwrap();
        conn.execute("INSERT INTO feedback_captures(id,session_id,submission_id,request_sha256,manifest,manifest_sha256) VALUES ('c','s','capture','request','旧档','digest')",[]).unwrap();
        conn.execute("INSERT INTO feedback_capture_files(capture_id,name,content,sha256,media_type) VALUES ('c','core.json',?1,'digest','application/json')",[b"\0\xff".as_slice()]).unwrap();
        conn.execute("INSERT INTO feedback_images(id,capture_id,submission_id,request_sha256,alt,content,sha256,media_type,width,height) VALUES ('image','c','upload','request','图',?1,'digest','image/png',1,2048)",[b"PNG bytes".as_slice()]).unwrap();
        let expected = initial
            + row_bytes(&["s", "first", "hash", "界界"], &[], 2).unwrap()
            + row_bytes(&["s"], &[], 2).unwrap()
            + row_bytes(
                &["i", "s", "sub", "request", "界", "digest"],
                &[b"BLOB DATA"],
                0,
            )
            .unwrap()
            + row_bytes(&["c", "s", "capture", "request", "旧档", "digest"], &[], 0).unwrap()
            + row_bytes(
                &["c", "core.json", "digest", "application/json"],
                &[b"\0\xff"],
                0,
            )
            .unwrap()
            + row_bytes(
                &[
                    "image",
                    "c",
                    "upload",
                    "request",
                    "图",
                    "digest",
                    "image/png",
                ],
                &[b"PNG bytes"],
                2,
            )
            .unwrap();
        assert_eq!(usage(&conn).unwrap().0, expected);
        assert!(row_bytes(&[], &[], usize::MAX).is_err());
        assert_eq!(reserve(&conn, u64::MAX).unwrap_err().status, 503);
    }

    #[test]
    fn policy_persists_and_old_over_limit_rows_remain_readable() {
        let conn = connection();
        add_action(&conn, "old", "saved history");
        let used = usage(&conn).unwrap().0;
        init(&conn, Some(used - 1), false).unwrap();
        init(&conn, None, false).unwrap();
        assert_eq!(usage(&conn).unwrap(), (used, used - 1));
        assert_eq!(reserve(&conn, 0).unwrap_err().status, 507);
        assert_eq!(
            conn.query_row("SELECT record FROM feedback_actions", [], |r| r
                .get::<_, String>(0))
                .unwrap(),
            "saved history"
        );
        init(&conn, Some(used), false).unwrap();
        reserve(&conn, 0).unwrap();
        assert_eq!(reserve(&conn, 1).unwrap_err().code, "feedback_storage_full");
        assert!(init(&conn, Some(0), false).is_err());
        assert!(init(&conn, Some(i64::MAX as u64 + 1), false).is_err());
    }

    #[test]
    fn missing_or_unknown_existing_policy_is_not_reset_on_restart() {
        let conn = connection();
        conn.execute("DELETE FROM feedback_budget_settings", [])
            .unwrap();
        init(&conn, None, false).unwrap();
        assert_eq!(
            conn.query_row("SELECT count(*) FROM feedback_budget_settings", [], |r| r
                .get::<_, i64>(
                0
            ))
            .unwrap(),
            0
        );
        assert_eq!(reserve(&conn, 0).unwrap_err().status, 503);
        assert!(init(&conn, Some(DEFAULT_LIMIT), false).is_err());
        init(&conn, None, true).unwrap();
        conn.execute_batch("PRAGMA ignore_check_constraints=ON; UPDATE feedback_budget_settings SET accounting_version=2;").unwrap();
        init(&conn, None, false).unwrap();
        assert!(init(&conn, Some(DEFAULT_LIMIT), false).is_err());
        assert_eq!(
            reserve(&conn, 0).unwrap_err().code,
            "feedback_storage_unavailable"
        );
    }

    #[test]
    fn unknown_tables_columns_and_sqlite_value_types_fail_closed() {
        for sql in [
            "CREATE TABLE feedback_future(value BLOB)",
            "CREATE TABLE Feedback_Future(value BLOB)",
            "ALTER TABLE feedback_actions ADD COLUMN future_payload BLOB",
            "INSERT INTO feedback_actions(session_id,submission_id,request_sha256,record,byte_length) VALUES ('s','sub','hash',x'0102',0)",
        ] {
            let conn = connection();
            conn.execute_batch(sql).unwrap();
            assert_eq!(reserve(&conn, 0).unwrap_err().status, 503, "{sql}");
        }
    }

    #[test]
    fn immediate_transactions_serialize_real_row_budget_between_connections() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("budget.sqlite3");
        let mut first = Connection::open(&path).unwrap();
        first.execute_batch(include_str!("schema.sql")).unwrap();
        first
            .execute(
                "INSERT INTO sessions(id,model_uid) VALUES ('s','budget-test-model')",
                [],
            )
            .unwrap();
        init(&first, None, true).unwrap();
        let charge = row_bytes(&["s", "one", "hash", "record"], &[], 2).unwrap();
        let limit = usage(&first).unwrap().0 + charge;
        init(&first, Some(limit), false).unwrap();
        let tx = first
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        reserve(&tx, charge).unwrap();
        add_action(&tx, "one", "record");
        let (send, receive) = std::sync::mpsc::channel();
        let writer = std::thread::spawn(move || {
            let mut second = Connection::open(&path).unwrap();
            second
                .busy_timeout(std::time::Duration::from_secs(5))
                .unwrap();
            send.send(()).unwrap();
            let tx = second
                .transaction_with_behavior(TransactionBehavior::Immediate)
                .unwrap();
            let error = reserve(&tx, charge).unwrap_err();
            assert_eq!(error.status, 507);
            assert_eq!(usage(&tx).unwrap(), (limit, limit));
        });
        receive
            .recv_timeout(std::time::Duration::from_secs(5))
            .unwrap();
        tx.commit().unwrap();
        writer.join().unwrap();
        drop(first);
        let reopened = Connection::open(dir.path().join("budget.sqlite3")).unwrap();
        init(&reopened, None, false).unwrap();
        assert_eq!(usage(&reopened).unwrap(), (limit, limit));
        assert_eq!(
            reopened
                .query_row("SELECT count(*) FROM feedback_actions", [], |r| r
                    .get::<_, i64>(0))
                .unwrap(),
            1
        );
    }
}
