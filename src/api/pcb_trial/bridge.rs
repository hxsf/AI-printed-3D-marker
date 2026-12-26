//! Local trial transport. Only the trusted producer which launched the API has
//! the other end of this unnamed socket. The HTTP surface has no finish route.
use super::{Host, claim, continuation, finish, load, native, pcb_inspect, stale};
use crate::{
    api::{artifact_response, run},
    snapshot::{hash, validate_trial_mesh, verify_file},
    store::{Error, Result, Store, session},
};
use axum::{
    Extension,
    extract::{Path, State},
    response::Response,
};
use base64::{Engine, engine::general_purpose::STANDARD};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};
use std::{
    io::{BufRead, BufReader, Read, Write},
    os::{fd::AsFd, unix::net::UnixStream},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
        mpsc::{self, SyncSender},
    },
    time::Duration,
};

// A single bounded notification coalesces simultaneous sends. The durable rows,
// not the notifications, hold the work. No SQL guard is held across host I/O.
enum Command {
    Wake,
    Probe(tokio::sync::oneshot::Sender<()>),
    Import(Vec<u8>, tokio::sync::oneshot::Sender<Vec<u8>>),
}
pub(super) struct Channel {
    tx: SyncSender<Command>,
    // Held only by the new import, from reservation through publication of loaded.
    // Neither a cold pending row nor a replay holds this permit.
    pub(super) registration: Arc<tokio::sync::Semaphore>,
    pub(super) loaded: Arc<std::sync::OnceLock<String>>,
    pub(super) alive: Arc<AtomicBool>,
}

impl Channel {
    pub(super) fn start(
        store: Arc<Store>,
        project: String,
        importing: bool,
        continuation: bool,
    ) -> Result<Self> {
        let socket = UnixStream::from(std::io::stdin().as_fd().try_clone_to_owned()?);
        if !socket.peer_addr()?.is_unnamed() || !socket.local_addr()?.is_unnamed() {
            return Err(super::unavailable());
        }
        socket.set_read_timeout(Some(Duration::from_secs(150)))?;
        socket.set_write_timeout(Some(Duration::from_secs(10)))?;
        let (tx, rx) = mpsc::sync_channel(2);
        let alive = Arc::new(AtomicBool::new(true));
        let connected = alive.clone();
        // A previous API may have died after handing off to FreeCAD. Never
        // start that request a second time, even if no result was recorded.
        store.connection()?.execute(
            "UPDATE pcb_trials SET status='rejected', result=json_object('reason','execution_uncertain')
             WHERE project_id=?1 AND (status='running' OR
              (status='queued' AND request_id IN (SELECT request_id FROM rect_pocket_lineage)))", [&project])?;
        std::thread::Builder::new()
            .name("pcb-local".into())
            .spawn(move || {
                let mut stream = BufReader::new(socket);
                while connected.load(Ordering::Acquire) {
                    let command = if importing {
                        match rx.recv_timeout(Duration::from_secs(1)) {
                            Ok(cmd) => cmd,
                            Err(mpsc::RecvTimeoutError::Disconnected) => break,
                            Err(mpsc::RecvTimeoutError::Timeout) => {
                                if idle_peer(&mut stream).is_err() {
                                    connected.store(false, Ordering::Release);
                                    let _ = close_queue(&store, &project);
                                    break;
                                }
                                continue;
                            }
                        }
                    } else {
                        let Ok(cmd) = rx.recv() else { break };
                        cmd
                    };
                    if !connected.load(Ordering::Acquire) {
                        break;
                    }
                    let result = match command {
                        Command::Probe(send) => idle_peer(&mut stream).map(|_| {
                            let _ = send.send(());
                        }),
                        Command::Wake => drain(&store, &project, &mut stream, continuation),
                        Command::Import(raw, send) => exchange(&mut stream, &raw, false)
                            .and_then(|line| send.send(line).map_err(|_| super::unavailable())),
                    };
                    if result.is_err() {
                        connected.store(false, Ordering::Release);
                        let _ = close_queue(&store, &project);
                        return;
                    }
                }
            })?;
        let channel = Self {
            tx,
            alive,
            registration: Arc::new(tokio::sync::Semaphore::new(1)),
            loaded: Default::default(),
        };
        channel.wake();
        Ok(channel)
    }
    pub(super) fn available(&self) -> bool {
        self.alive.load(Ordering::Acquire)
    }
    pub(super) fn wake(&self) {
        let _ = self.tx.try_send(Command::Wake);
    }
    pub(super) fn disable(&self) {
        self.alive.store(false, Ordering::Release);
        self.wake();
    }
    pub(super) async fn probe(&self) -> Result<()> {
        let (send, recv) = tokio::sync::oneshot::channel();
        self.tx
            .try_send(Command::Probe(send))
            .map_err(|_| super::unavailable())?;
        tokio::time::timeout(Duration::from_secs(2), recv)
            .await
            .map_err(|_| super::unavailable())?
            .map_err(|_| super::unavailable())
    }
    pub(super) async fn import(&self, raw: Vec<u8>) -> Result<Vec<u8>> {
        self.enqueue_root(raw)?
            .await
            .map_err(|_| super::import::uncertain())
    }

    // Split enqueue from waiting so creation can seal its settings generation
    // at handoff without retaining a lock while the socket does CAD work.
    pub(super) fn enqueue_root(
        &self,
        raw: Vec<u8>,
    ) -> Result<tokio::sync::oneshot::Receiver<Vec<u8>>> {
        let (send, recv) = tokio::sync::oneshot::channel();
        if !self.available()
            || self.loaded.get().is_some()
            || self.tx.try_send(Command::Import(raw, send)).is_err()
        {
            return Err(super::import::uncertain());
        }
        Ok(recv)
    }
}

fn close_queue(store: &Store, project: &str) -> Result<()> {
    store.connection()?.execute(
        "UPDATE pcb_trials SET status='rejected',result=json_object('reason',
           CASE WHEN status='running' THEN 'execution_uncertain' ELSE 'host_unavailable' END)
         WHERE project_id=?1 AND status IN ('queued','running')",
        [project],
    )?;
    Ok(())
}

// Only the exclusive reader probes a quiescent socket. Neither a closed
// producer nor unsolicited bytes may authorize another model proposal.
fn idle_peer(stream: &mut BufReader<UnixStream>) -> Result<()> {
    stream.get_ref().set_nonblocking(true)?;
    let waiting = matches!(stream.fill_buf(),Err(e) if e.kind()==std::io::ErrorKind::WouldBlock);
    stream.get_ref().set_nonblocking(false)?;
    if !waiting {
        return Err(super::unavailable());
    }
    Ok(())
}

// Imports and edits share this sole bounded reader/writer. Do not split
// stdin, print packet contents, or keep a database lock while waiting.
fn exchange(stream: &mut BufReader<UnixStream>, raw: &[u8], continued: bool) -> Result<Vec<u8>> {
    // The LF terminator counts toward the limit. Imports, first edits and
    // ordinary PCB work retain the old 64 KiB frame.
    let limit = if continued { 384 * 1024 } else { 65536 };
    if raw.len() >= limit {
        return Err(invalid());
    }
    stream.get_mut().write_all(raw)?;
    stream.get_mut().write_all(b"\n")?;
    let mut line = Vec::new();
    stream
        .by_ref()
        .take(8 * 1024 * 1024)
        .read_until(b'\n', &mut line)?;
    if line.last() != Some(&b'\n') {
        return Err(super::unavailable());
    }
    Ok(line)
}

fn drain(
    store: &Store,
    project: &str,
    stream: &mut BufReader<UnixStream>,
    continuation: bool,
) -> Result<()> {
    loop {
        let request: Option<String> = store.connection()?.query_row(
            "SELECT request_id FROM pcb_trials WHERE project_id=?1 AND status='queued' ORDER BY message_id LIMIT 1",
            [project], |r|r.get(0)).optional()?;
        let Some(id) = request else { return Ok(()) };
        let job = match claim(store, project, &id) {
            Ok(Some(job)) => job,
            // A running slot cannot be taken over. A superseding message
            // has already sent a separate wake-up for its own queued row.
            Ok(None) => return Ok(()),
            Err(Error {
                code: "stale_selection",
                ..
            }) => {
                // A stale imported root can be detected while loading the row,
                // before claim has a Trial to reject. Never spin on that row.
                store.connection()?.execute(
                    "UPDATE pcb_trials SET status='rejected',result=json_object('reason','stale_selection')
                     WHERE request_id=?1 AND project_id=?2 AND status='queued'", params![id,project])?;
                continue;
            }
            Err(Error {
                code: "project_busy",
                ..
            }) => {
                store.connection()?.execute(
                    "UPDATE pcb_trials SET status='rejected',result=json_object('reason','project_busy')
                     WHERE request_id=?1 AND status='queued'", [&id])?;
                continue;
            }
            Err(error) => return Err(error),
        };
        let raw = serde_json::to_vec(&job)?;
        let continued = job["kind"] == continuation::KIND;
        if continued && !continuation {
            return Err(invalid());
        }
        let line = exchange(stream, &raw, continued)?;
        let done = Reply::parse(&line).and_then(|response| {
            let files = verify(&job, &hash(&raw), &response)?;
            finish(store, project, &job, &response.result, |conn| {
                register(conn, &job, &response.result, files)
            })
        });
        // Superseded requests already have a terminal receipt. An invalid host
        // result never leaves a running slot or a partly registered preview.
        if done.is_err() {
            store.connection()?.execute(
                "UPDATE pcb_trials SET status='rejected',result=json_object('reason','verification_failed')
                 WHERE request_id=?1 AND status='running'", [&id])?;
        }
    }
}

fn invalid() -> Error {
    Error::invalid("Invalid private trial result")
}

const MODELS: [(&str, &str); 4] = [
    ("model.glb", "model/gltf-binary"),
    ("model.stl", "model/stl"),
    ("model.brep", "application/octet-stream"),
    ("geometry-index.json", "application/json"),
];

// serde_json::Value normally keeps only the last occurrence of a key.
// Do not discard conflicting wire, provenance or manifest evidence, even
// when two names have different JSON escaping.
#[derive(serde::Deserialize)]
struct Evidence(#[serde(deserialize_with = "unique")] Value);

fn unique<'de, D: serde::Deserializer<'de>>(input: D) -> std::result::Result<Value, D::Error> {
    use serde::de::{Error as _, MapAccess, SeqAccess, Visitor};
    struct ReadValue;
    impl<'de> Visitor<'de> for ReadValue {
        type Value = Value;
        fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.write_str("JSON with unique object members")
        }
        fn visit_unit<E>(self) -> std::result::Result<Value, E> {
            Ok(Value::Null)
        }
        fn visit_bool<E>(self, v: bool) -> std::result::Result<Value, E> {
            Ok(v.into())
        }
        fn visit_str<E>(self, v: &str) -> std::result::Result<Value, E> {
            Ok(v.into())
        }
        fn visit_i64<E>(self, v: i64) -> std::result::Result<Value, E> {
            Ok(v.into())
        }
        fn visit_u64<E>(self, v: u64) -> std::result::Result<Value, E> {
            Ok(v.into())
        }
        fn visit_f64<E>(self, v: f64) -> std::result::Result<Value, E> {
            Ok(v.into())
        }
        fn visit_seq<S: SeqAccess<'de>>(
            self,
            mut input: S,
        ) -> std::result::Result<Value, S::Error> {
            let mut rows = Vec::new();
            while let Some(Evidence(row)) = input.next_element()? {
                rows.push(row);
            }
            Ok(Value::Array(rows))
        }
        fn visit_map<M: MapAccess<'de>>(
            self,
            mut input: M,
        ) -> std::result::Result<Value, M::Error> {
            let mut fields = serde_json::Map::new();
            while let Some(k) = input.next_key::<String>()? {
                if fields.contains_key(&k) {
                    return Err(M::Error::custom("Duplicate evidence key"));
                }
                fields.insert(k, input.next_value::<Evidence>()?.0);
            }
            Ok(Value::Object(fields))
        }
    }
    input.deserialize_any(ReadValue)
}

pub(super) fn evidence(raw: &[u8]) -> Result<Value> {
    serde_json::from_slice::<Evidence>(raw)
        .map(|v| v.0)
        .map_err(|_| invalid())
}

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct Reply {
    wire_sha256: String,
    #[serde(deserialize_with = "unique")]
    result: Value,
    #[serde(default, deserialize_with = "unique")]
    files: Value,
    #[serde(default, deserialize_with = "native::packet")]
    native: Option<native::Envelope>,
}

impl Reply {
    fn parse(line: &[u8]) -> Result<Self> {
        // Serde also accepts positional arrays for structs. The producer
        // contract is a JSON object with a named, optional native member.
        if line.iter().find(|b| !b.is_ascii_whitespace()) != Some(&b'{') {
            return Err(invalid());
        }
        serde_json::from_slice(line).map_err(|_| invalid())
    }
}

fn bytes(reply: &Reply, name: &str) -> Result<Vec<u8>> {
    let encoded = reply.files[name].as_str().ok_or_else(invalid)?;
    let content = STANDARD.decode(encoded).map_err(|_| invalid())?;
    if content.is_empty() || content.len() > 4 * 1024 * 1024 {
        return Err(invalid());
    }
    verify_file(&content, &reply.result["artifacts"][name], name)?;
    Ok(content)
}

fn digest(s: &str) -> bool {
    s.len() == 64
        && s.bytes()
            .all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f'))
}

fn verify_binding(job: &Value, result: &Value, proof: &Value) -> Result<()> {
    let pick = &job["inspection"];
    let mark = &proof["mark"];
    let root_only = super::r1(pick) || super::pocket(pick);
    let edge = &job["lineage"];
    let parent = &result["parent"]["identity"];
    let source = &mark["root_version"];
    let selection = &mark["selection"];
    let reference = &selection["reference"];
    let decision = &mark["decision"];
    let mut expected_inspection = if root_only {
        json!({"cad_reference":pick["cad_reference"],"anchor_mm":pick["anchor_mm"],
               "manifest_sha256":pick["manifest_sha256"]})
    } else {
        pick.clone()
    };
    if super::rect::dynamic(pick) && mark["inspection"].get("binding").is_some() {
        expected_inspection["binding"] = pick["binding"].clone();
    }
    // The retained BREP has a native ID independent of the API's root UUID.
    // A child inherits the original selection but its *actual* projected point
    // is on the direct parent's moved top, never the root or the last sibling.
    let mut anchor: [f64; 3] = serde_json::from_value(pick["anchor_mm"].clone())?;
    let projected: [f64; 3] = serde_json::from_value(selection["anchor_mm"].clone())?;
    if !root_only {
        anchor[0] += edge["before_mm"].as_f64().ok_or_else(invalid)? - 20.;
    }
    if job["kind"] == continuation::KIND {
        let archive = &job["parent_archive"];
        anchor[2] = -edge["before_mm"].as_f64().ok_or_else(invalid)?;
        if !super::rect::dynamic(pick)
            || result["parent"] != archive["version"]
            || source != &archive["root_version"]
            || proof["root_fcstd_sha256"] != source["fcstd_sha256"]
            || reference != &archive["floor_reference"]
            || mark["inspection"]["binding"] != pick["binding"]
            || job["origin"]["candidate_id"] != parent["preview_id"]
            || job["origin"]["manifest_sha256"] != result["parent"]["manifest_sha256"]
            || edge["parent_id"] != parent["preview_id"]
            || result["version"]["fcstd_sha256"] == source["fcstd_sha256"]
        {
            return Err(invalid());
        }
    } else if let Some(origin) = job.get("origin") {
        if root_only
            || origin["candidate_id"] != parent["preview_id"]
            || origin["manifest_sha256"] != result["parent"]["manifest_sha256"]
            || edge["parent_id"] != parent["preview_id"]
            || ["preview_id", "geometry_sha256", "version", "model_uid"]
                .iter()
                .any(|&k| reference[k] != parent[k])
            || reference["kind"] != "face"
            || reference["part_id"] != "Board"
            || !reference["element_id"]
                .as_str()
                .is_some_and(|s| s.starts_with("face-"))
        {
            return Err(invalid());
        }
    } else if reference != &pick["cad_reference"]
        || source != &result["parent"]
        || edge["parent_id"] != edge["root_id"]
    {
        return Err(invalid());
    }
    if proof["parent"] != result["parent"]
        || mark["source_version"] != proof["parent"]
        || source["identity"] != pick["cad_identity"]
        || source["manifest_sha256"] != pick["manifest_sha256"]
        || edge["root_id"] != pick["source_context"]["base_preview_id"]
        || mark["root_id"] != pick["cad_identity"]["preview_id"]
        || mark["parent_id"] != parent["preview_id"]
        || mark["origin"] != job["origin"]
        || result["origin"] != job["origin"]
        || [
            "root_id",
            "parent_id",
            "before_mm",
            "step_mm",
            "after_mm",
            "total_mm",
        ]
        .iter()
        .any(|&k| mark[k] != result[k])
        || ["before_mm", "step_mm", "after_mm", "total_mm"]
            .iter()
            .any(|&k| mark[k].as_f64() != edge[k].as_f64())
        || proof["expected_old_mm"].as_f64() != job["expected_old_mm"].as_f64()
        || proof["driver"] != pick["driver"]["name"]
        || proof["driver"] != result["driver_id"]
        || decision["selection_id"] != result["selection_id"]
        || !decision["selection_id"].as_str().is_some_and(digest)
        || ["kind", "op", "driver_id", "operand_mm"]
            .iter()
            .any(|&k| decision[k] != job["decision"][k])
        || mark["inspection"] != expected_inspection
        || mark["request_id"] != job["request_id"]
        || mark["scope"] != "preview_only"
        || !mark["job_sha256"].as_str().is_some_and(digest)
        || mark["job_sha256"] != result["job_sha256"]
        || selection["feature"] != pick["feature"]
        || selection["normal"] != pick["normal"]
        || projected
            .iter()
            .zip(anchor)
            .any(|(a, b)| (a - b).abs() > 1e-6)
    {
        return Err(invalid());
    }
    Ok(())
}

#[derive(Default)]
struct Verified {
    models: Vec<Vec<u8>>,
    selection: Value,
    native: Option<native::Archive>,
}

// The producer already reopened the native child and performed the two
// Boolean differences. Require consistent evidence of *where* material was
// removed, independently of its reported volume or a reused face ordinal.
fn verify_pocket(
    result: &Value,
    proof: &Value,
    native: &Value,
    changes: &[Value],
    index: &Value,
    after: f64,
) -> Result<()> {
    let [change] = changes else {
        return Err(invalid());
    };
    let region = &change["regions"]["removed"];
    let removed = region["volume_mm3"].as_f64().ok_or_else(invalid)?;
    let identity = &result["version"]["identity"];
    let child_hash = &result["version"]["fcstd_sha256"];
    let parent = &result["parent"];
    let checks = &proof["native_checks"];
    let bound = &region["bbox_mm"];
    let min: [f64; 3] = serde_json::from_value(bound["min"].clone())?;
    let max: [f64; 3] = serde_json::from_value(bound["max"].clone())?;
    if !(after > 15. && after <= 17.)
        || result["before_mm"].as_f64() != Some(15.)
        || parent["fcstd_sha256"] != pcb_inspect::POCKET_FCSTD
        || proof["root_fcstd_sha256"] != pcb_inspect::POCKET_FCSTD
        || !child_hash.as_str().is_some_and(digest)
        || *child_hash == parent["fcstd_sha256"]
        || identity["geometry_sha256"] == parent["identity"]["geometry_sha256"]
        || identity["preview_id"] == parent["identity"]["preview_id"]
        || native["native_file_sha256"] != *child_hash
        || native["type"] != "Length"
        || native["part_id"] != "Body"
        || native["feature"] != "Pocket"
        || proof["driver"] != "Pocket.Length"
        || proof["feature"] != "Pocket"
        || checks["dependents"] != json!(["Pocket001", "Pocket002"])
        || checks["pad_mm"].as_f64() != Some(100.)
        || checks["pocket001_mm"].as_f64() != Some(50.)
        || checks["pocket002_type"] != "ThroughAll"
        || !checks["profiles_sha256"].as_str().is_some_and(digest)
        || !checks["fixed_properties_sha256"]
            .as_str()
            .is_some_and(digest)
        || [result, proof, native].iter().any(|p| {
            p["pocket_depth_mm"].as_f64() != Some(after) || p["floor_z_mm"].as_f64() != Some(-after)
        })
        || change["part_id"] != "Body"
        || change["regions"].get("added") != Some(&Value::Null)
        || region["solid_count"] != 1
        || region["brep"] != "removed/model.brep"
        || proof["removed_mm3"].as_f64() != Some(removed)
        || result["removed_mm3"].as_f64() != Some(removed)
        || (removed - pcb_inspect::POCKET_AREA_MM2 * (after - 15.)).abs() > 1e-4
        || min
            .into_iter()
            .zip([-45., -10., -after])
            .any(|(x, y)| (x - y).abs() > 1e-5)
        || max
            .into_iter()
            .zip([55., 10., -15.])
            .any(|(x, y)| (x - y).abs() > 1e-5)
    {
        return Err(invalid());
    }
    pcb_inspect::check_pocket_floor(index, identity, &proof["pocket_floor_reference"], after)
}

// Check the host's evidence and actual mesh bytes before entering SQLite.
// Geometry and readback are produced only by the pre-bound local fixture.
fn verify(job: &Value, wire: &str, reply: &Reply) -> Result<Verified> {
    let result = &reply.result;
    if reply.wire_sha256 != wire
        || result["request_id"] != job["request_id"]
        || (reply.native.is_some()
            && (result["status"] != "preview_only" || !super::rect::dynamic(&job["inspection"])))
    {
        return Err(invalid());
    }
    if result["status"] == "rejected" {
        return Ok(Verified::default());
    }
    if job["kind"] == continuation::KIND {
        // The continuation response carries only the Pocket result. No
        // extra host fields, embedded parent packet or other driver data.
        let fields = [
            "request_id",
            "status",
            "job_sha256",
            "candidate_id",
            "artifacts",
            "version",
            "parent",
            "write_supported",
            "confirmation_required",
            "before_mm",
            "after_mm",
            "step_mm",
            "total_mm",
            "root_id",
            "parent_id",
            "selection_id",
            "driver_id",
            "origin",
            "pocket_depth_mm",
            "floor_z_mm",
            "removed_mm3",
        ];
        if reply.native.is_none()
            || result.as_object().map(|o| o.len()) != Some(fields.len())
            || fields.iter().any(|k| result.get(*k).is_none())
            || result["version"].as_object().map(|o| o.len()) != Some(3)
        {
            return Err(invalid());
        }
    }
    let identity = &result["version"]["identity"];
    let pick = &job["inspection"];
    let files = MODELS
        .iter()
        .map(|(name, _)| bytes(reply, name))
        .collect::<Result<Vec<_>>>()?;
    let proof = evidence(&bytes(reply, "provenance.json")?)?;
    let readback = evidence(&bytes(reply, "readback.json")?)?;
    let comparison = evidence(&bytes(reply, "diff/diff.json")?)?;
    verify_binding(job, result, &proof)?;
    let r1 = super::r1(pick);
    let pocket = super::pocket(pick);
    let dynamic = super::rect::dynamic(pick);
    let child_version = if dynamic {
        super::rect::CHILD
    } else if pocket {
        "partdesign-v2"
    } else if r1 {
        "r1-native-v2"
    } else {
        "pcb-v2"
    };
    let edge = &job["lineage"];
    let parent = &result["parent"]["identity"];
    let delta = edge["step_mm"].as_f64().ok_or_else(invalid)?;
    if result["status"] != "preview_only"
        || !result["candidate_id"]
            .as_str()
            .and_then(|s| s.strip_prefix("preview-"))
            .is_some_and(digest)
        || result["candidate_id"] != identity["preview_id"]
        || identity["version"] != child_version
        || identity["part_id"] != pick["cad_identity"]["part_id"]
        || identity["model_uid"] != pick["cad_identity"]["model_uid"]
        || !result["version"]["manifest_sha256"]
            .as_str()
            .is_some_and(digest)
        || identity["geometry_sha256"] != hash(&files[2])
        || comparison["before"] != *parent
        || comparison["after"] != *identity
    {
        return Err(invalid());
    }
    let changes = comparison["changes"].as_array().ok_or_else(invalid)?;
    let after = edge["after_mm"].as_f64().ok_or_else(invalid)?;
    let index = validate_trial_mesh(
        identity,
        &files[3],
        &files[1],
        &files[0],
        dynamic.then_some(&pick["cad_identity"]),
    )?;
    if dynamic {
        super::rect::Binding::read(&pick["binding"])?
            .check_child(result, &proof, &readback, changes, &index, after)?;
    } else if pocket {
        verify_pocket(result, &proof, &readback, changes, &index, after)?;
    } else if r1 {
        let added = result["added_mm3"].as_f64().ok_or_else(invalid)?;
        let top = result["left_top_mm"].as_f64().ok_or_else(invalid)?;
        if proof["driver"] != "Left.Height"
            || changes.len() != 1
            || changes[0]["part_id"] != "left"
            || !changes[0]["regions"]["removed"].is_null()
            || changes[0]["regions"]["added"]["volume_mm3"].as_f64() != Some(added)
            || proof["added_mm3"].as_f64() != Some(added)
            || (added - 64. * delta).abs() > 1e-6
            || (top - (3. + after)).abs() > 1e-6
            || [&proof, &readback].iter().any(|p| {
                p["left_height_mm"].as_f64() != Some(after)
                    || p["left_top_mm"].as_f64() != Some(top)
            })
        {
            return Err(invalid());
        }
    } else {
        let sweep = &proof["clearance"];
        // Inner wall at +44, board half-width 8, insertion sweep 18.
        let expected_gap = 44.0 - (after + 8.0 + 18.0);
        let dx = json!([delta, 0.0, 0.0]);
        let expected = json!({"Board":dx,"KnobHole":dx,"Recess":dx,"Stop":dx,
        "Housing":[0.0,0.0,0.0],"CableOpening":[0.0,0.0,0.0]});
        if proof["driver"] != "Layout.BoardX"
            || changes.len() != 2
            || changes[0]["part_id"] != "Board"
            || changes[1]["part_id"] != "Panel"
            || proof["board_x_mm"] != result["after_mm"]
            || readback["board_x_mm"] != result["after_mm"]
            || proof["delta_mm"] != expected
            || proof["delta_mm"] != result["delta_mm"]
            || sweep != &result["clearance"]
            || sweep["passes"] != true
            || sweep["basis"]["sweep_size_mm"] != job["sweep_size_mm"]
            || sweep["basis"]["minimum_gap_mm"] != job["minimum_gap_mm"]
            || sweep["basis"]["id"] != "public-harness-v1"
            || sweep["basis"]["axis"] != "+X"
            || sweep["basis"]["axis_yz_mm"] != json!([13, 12])
            || sweep["overlap_mm3"].as_f64() != Some(0.0)
            || !sweep["gap_mm"]
                .as_f64()
                .is_some_and(|v| v + 1e-7 >= 1.0 && (v - expected_gap).abs() <= 1e-7)
        {
            return Err(invalid());
        }
    }
    Ok(Verified {
        native: reply
            .native
            .as_ref()
            .map(|packet| packet.verify(job, result, &proof, &reply.files))
            .transpose()?,
        models: files,
        selection: proof["mark"]["selection"].clone(),
    })
}

// The producer reprojects on the retained BREP. Independently require the
// exact face in the registered direct parent's index, not just a face-shaped ID.
fn registered_face(index: &Value, selection: &Value) -> Result<()> {
    let face = index["faces"]
        .as_array()
        .and_then(|faces| {
            faces
                .iter()
                .find(|face| face["reference"] == selection["reference"])
        })
        .ok_or_else(invalid)?;
    let description = &face["description"];
    let bbox = &description["bbox_mm"];
    let point: [f64; 3] = serde_json::from_value(selection["anchor_mm"].clone())?;
    let min: [f64; 3] = serde_json::from_value(bbox["min"].clone())?;
    let max: [f64; 3] = serde_json::from_value(bbox["max"].clone())?;
    if description["geometry_type"] != "PLANE"
        || (max[2] - min[2]).abs() > 1e-6
        || (0..3).any(|i| point[i] < min[i] - 1e-6 || point[i] > max[i] + 1e-6)
    {
        return Err(invalid());
    }
    Ok(())
}

fn register(conn: &Connection, job: &Value, result: &Value, checked: Verified) -> Result<Value> {
    if let Some(origin) = job.get("origin") {
        // finish has already verified the parent and all four file hashes
        // inside this transaction. Do this check before the first blob insert.
        let index: Vec<u8> = conn.query_row(
            "SELECT content FROM pcb_trial_artifacts WHERE request_id=?1
             AND candidate_id=?2 AND name='geometry-index.json'",
            params![
                origin["request_id"].as_str(),
                origin["candidate_id"].as_str()
            ],
            |r| r.get(0),
        )?;
        registered_face(&serde_json::from_slice(&index)?, &checked.selection)?;
    }
    let request = job["request_id"].as_str().ok_or_else(invalid)?;
    let sid = job["inspection"]["session_id"]
        .as_str()
        .ok_or_else(invalid)?;
    let candidate = result["candidate_id"].as_str().ok_or_else(invalid)?;
    let mut artifacts = Vec::new();
    for ((name, media), content) in MODELS.into_iter().zip(checked.models) {
        let sha = hash(&content);
        conn.execute(
            "INSERT INTO pcb_trial_artifacts(request_id,candidate_id,name,sha256,content)
          VALUES (?1,?2,?3,?4,?5)",
            params![request, candidate, name, sha, content],
        )?;
        artifacts.push(
            json!({"name":name,"sha256":sha,"byte_length":content.len(),"media_type":media,
            "download_url":format!("/v1/sessions/{sid}/pcb-trials/{request}/artifacts/{name}")}),
        );
    }
    let mut item = json!({"request_id":request,"candidate_id":candidate,"identity":result["version"]["identity"],
        "manifest_sha256":result["version"]["manifest_sha256"],"artifacts":artifacts,
        "parent":{"identity":result["parent"]["identity"],
                  "manifest_sha256":result["parent"]["manifest_sha256"]},
        "before_mm":result["before_mm"],"after_mm":result["after_mm"]});
    if super::pocket(&job["inspection"]) {
        for key in ["pocket_depth_mm", "floor_z_mm", "removed_mm3"] {
            item[key] = result[key].clone();
        }
    } else if super::r1(&job["inspection"]) {
        item["left_top_mm"] = result["left_top_mm"].clone();
        item["added_mm3"] = result["added_mm3"].clone();
    } else {
        item["gap_mm"] = result["clearance"]["gap_mm"].clone();
        item["overlap_mm3"] = result["clearance"]["overlap_mm3"].clone();
        item["delta_mm"] = result["delta_mm"].clone();
    }
    if let Some(archive) = checked.native {
        item["native_file"] = archive.store(conn, request, candidate)?;
    }
    Ok(item)
}

pub(super) async fn download(
    State(store): State<Arc<Store>>,
    Extension(host): Extension<Arc<Host>>,
    Path((sid, request, name)): Path<(String, String, String)>,
) -> Result<Response> {
    let (_, media) = MODELS
        .into_iter()
        .find(|(n, _)| *n == name)
        .ok_or_else(Error::missing)?;
    let (content, sha) = run(store, move |store| {
        let mut conn = store.connection()?;
        let tx = conn.transaction()?;
        let trial = load(&tx, &host.project_id, &request)?;
        if trial.sid != sid || trial.status != "preview_only" {
            return Err(Error::missing());
        }
        let context = &trial.inspection["source_context"];
        let state = session(&tx, &sid)?;
        if state["current_preview_id"] != context["base_preview_id"]
            || state["input_revision"] != context["expected_input_revision"]
        {
            return Err(stale());
        }
        let result = trial.result.ok_or_else(Error::missing)?;
        let candidate = &result["candidate"];
        let descriptor = candidate["artifacts"]
            .as_array()
            .and_then(|a| a.iter().find(|a| a["name"] == name))
            .ok_or_else(invalid)?;
        let (content, sha): (Vec<u8>, String) = tx
            .query_row(
                "SELECT content,sha256 FROM pcb_trial_artifacts
                 WHERE request_id=?1 AND candidate_id=?2 AND name=?3",
                params![request, candidate["candidate_id"].as_str(), name],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()?
            .ok_or_else(Error::missing)?;
        tx.commit()?;
        if candidate["request_id"] != request
            || descriptor["sha256"] != sha
            || descriptor["byte_length"] != content.len()
            || hash(&content) != sha
        {
            return Err(invalid());
        }
        Ok((content, sha))
    })
    .await?;
    Ok(artifact_response((content, sha, media.to_owned())))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn repeated_keys_in_nested_geometry_or_response_are_invalid() {
        assert!(
            Reply::parse(br#"{"wire_sha256":"x","result":{"version":{"a":1,"\u0061":1}}}"#)
                .is_err()
        );
        assert!(
            Reply::parse(br#"{"wire_sha256":"x","result":{},"files":{"a":"x","a":"x"}}"#).is_err()
        );
        assert!(evidence(br#"{"faces":[{"floor":1,"floor":1}]}"#).is_err());
        assert!(evidence(br#"{"faces":[{"floor":1},{"floor":1}]}"#).is_ok());
    }

    #[test]
    fn selected_native_requires_a_single_complete_named_packet() -> Result<()> {
        let base = r#""wire_sha256":"w","result":{"request_id":"r","status":"rejected"}"#;
        let packet =
            r#"{"schema":"rect-pocket-native/v1","manifest_base64":"YQ==","fcstd_base64":"Yg=="}"#;
        let legacy = Reply::parse(format!("{{{base}}}").as_bytes())?;
        let job =
            json!({"request_id":"r","inspection":{"cad_identity":{"version":"rect-pocket-v1"}}});
        assert!(legacy.native.is_none() && verify(&job, "w", &legacy).is_ok());
        let parse = |value: &str| Reply::parse(format!("{{{base},\"native\":{value}}}").as_bytes());
        let with_packet = parse(packet)?;
        assert!(with_packet.native.is_some() && verify(&job, "w", &with_packet).is_err());
        for bad in [
            "null",
            "false",
            "{}",
            r#"["rect-pocket-native/v1","YQ==","Yg=="]"#,
            r#"{"schema":"rect-pocket-native/v1","fcstd_base64":"Yg=="}"#,
            &packet.replace("{", r#"{"path":"model.FCStd","#),
            &packet.replace("{", r#"{"schema":"wrong","#),
            &format!(r#"{packet},"native":{packet}"#),
        ] {
            assert!(parse(bad).is_err());
        }
        assert!(Reply::parse(br#"["w",{}]"#).is_err());
        Ok(())
    }

    // Contract-only mutations. The CLI browser test separately opens and
    // measures the producer's real STL, GLB, BREP and native readback.
    #[test]
    fn pocket_evidence_requires_the_child_floor_and_the_same_removed_region() {
        let id = json!({"model_uid":"public-freecad-partdesign","part_id":"Body",
            "version":"partdesign-v2","preview_id":"child","geometry_sha256":hash(b"body")});
        let mut floor = id.clone();
        floor["kind"] = json!("face");
        floor["element_id"] = json!("face-0031");
        let mut faces = vec![Value::Null; 23];
        faces[0] = json!({"reference":floor,"element_id":"face-0031","description":{
            "geometry_type":"PLANE","area_mm2":1633.287315,
            "bbox_mm":{"min":[-45,-10,-17],"max":[55,10,-17]}}});
        let mut evidence = json!({
            "result":{"before_mm":15,"pocket_depth_mm":17,"floor_z_mm":-17,"removed_mm3":3266.57463,
                "parent":{"fcstd_sha256":pcb_inspect::POCKET_FCSTD,"identity":{"preview_id":"root"}},
                "version":{"identity":id,"fcstd_sha256":hash(b"child")}},
            "index":{"identity":id,"faces":faces,"edges":vec![Value::Null; 63]},
            "proof":{"driver":"Pocket.Length","feature":"Pocket","pocket_floor_reference":floor,
                "root_fcstd_sha256":pcb_inspect::POCKET_FCSTD,"pocket_depth_mm":17,
                "floor_z_mm":-17,"removed_mm3":3266.57463,"native_checks":{
                    "dependents":["Pocket001","Pocket002"],"pad_mm":100,"pocket001_mm":50,
                    "pocket002_type":"ThroughAll","profiles_sha256":hash(b"profiles"),
                    "fixed_properties_sha256":hash(b"fixed")}},
            "native":{"type":"Length","part_id":"Body","feature":"Pocket","pocket_depth_mm":17,
                "floor_z_mm":-17,"native_file_sha256":hash(b"child")},
            "changes":[{"part_id":"Body","regions":{"added":null,"removed":{"solid_count":1,
                "volume_mm3":3266.57463,"brep":"removed/model.brep",
                "bbox_mm":{"min":[-45,-10,-17],"max":[55,10,-15]}}}}]
        });
        let validate = |v: &Value| {
            verify_pocket(
                &v["result"],
                &v["proof"],
                &v["native"],
                v["changes"].as_array().unwrap(),
                &v["index"],
                17.,
            )
        };
        validate(&evidence).unwrap();
        for (field, wrong) in [
            ("/native/floor_z_mm", json!(-15)),
            (
                "/native/native_file_sha256",
                json!(pcb_inspect::POCKET_FCSTD),
            ),
            ("/proof/pocket_floor_reference/preview_id", json!("root")),
            ("/proof/native_checks/pocket002_type", json!("Length")),
            ("/index/faces/0/description/bbox_mm/min/2", json!(-16)),
            ("/changes/0/regions/removed/bbox_mm/max/0", json!(54)),
            ("/changes/0/regions/removed/volume_mm3", json!(3000)),
            ("/changes/0/regions/added", json!({})),
        ] {
            let mut altered = evidence.clone();
            *altered.pointer_mut(field).unwrap() = wrong;
            assert!(validate(&altered).is_err(), "{field}");
        }
        evidence["index"]["parts"] = json!([]);
        assert!(validate(&evidence).is_err());
        evidence["index"].as_object_mut().unwrap().remove("parts");
        evidence["index"]["faces"][1] = evidence["index"]["faces"][0].clone();
        assert!(validate(&evidence).is_err());
    }

    #[test]
    fn parent_face_requires_the_exact_version_and_transferred_point() {
        let top = json!({"part_id":"Board","element_id":"face-0006","preview_id":"parent"});
        let index = json!({"faces":[{"reference":top,"description":{
            "geometry_type":"PLANE","bbox_mm":{"min":[8,8,12.6],"max":[24,18,12.6]}}}]});
        let selection = json!({"reference":top,"anchor_mm":[19,13,12.6]});
        registered_face(&index, &selection).unwrap();
        for (key, wrong) in [("element_id", "face-0001"), ("preview_id", "other")] {
            let mut forged = selection.clone();
            forged["reference"][key] = json!(wrong);
            assert!(registered_face(&index, &forged).is_err());
        }
        let mut missed = selection.clone();
        missed["anchor_mm"] = json!([25, 13, 12.6]);
        assert!(registered_face(&index, &missed).is_err());
        missed["anchor_mm"] = json!([19, 13, 12.4]);
        assert!(registered_face(&index, &missed).is_err());
    }
}
