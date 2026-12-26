use crate::{
    agent_supervisor::AgentSupervisor,
    api::run,
    cad_review::CadWorker,
    contract::{CadReviewInput, EntityKind, GeometryReference},
    message_files::{self, FileReceipt},
    message_source::{self, SourceContext},
    snapshot::hash,
    store::{Error, Result, Store, parse},
};
#[cfg(feature = "pcb-inspect")]
use crate::{
    api::pcb_trial,
    provider::{Provider, selected},
};
use rusqlite::{Connection, OptionalExtension, Row, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{collections::HashSet, sync::Arc};
use uuid::Uuid;

const PAGE_SIZE: usize = 20;
const MAX_ATTACHMENTS: usize = 16;
const MAX_FROZEN_BYTES: usize = 1024 * 1024;

#[derive(Deserialize, Serialize)]
pub(crate) enum FileAction {
    #[serde(rename = "build_freecad")]
    BuildFreecad,
    #[serde(rename = "import_fcstd")]
    ImportFcstd,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct MessageInput {
    submission_id: String,
    text: String,
    attachments: Vec<AttachmentInput>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    files: Vec<FileReceipt>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) file_action: Option<FileAction>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    source_context: Option<SourceContext>,
    #[serde(
        default,
        skip_serializing_if = "Option::is_none",
        deserialize_with = "local_recipe"
    )]
    pub(crate) local_initial: Option<String>,
    #[cfg(feature = "pcb-inspect")]
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) pcb_trial: Option<pcb_trial::Submission>,
    #[cfg(feature = "pcb-inspect")]
    #[serde(
        default,
        skip_serializing_if = "Option::is_none",
        deserialize_with = "pcb_trial::create::target"
    )]
    pub(crate) pocket_create: Option<pcb_trial::create::Target>,
}

// An unknown or null recipe must not downgrade to an ordinary message.
fn local_recipe<'de, D: serde::Deserializer<'de>>(
    d: D,
) -> std::result::Result<Option<String>, D::Error> {
    let recipe = String::deserialize(d)?;
    if !message_source::local_recipe(&recipe) {
        return Err(serde::de::Error::custom("Unknown local initial recipe"));
    }
    Ok(Some(recipe))
}

#[cfg(feature = "pcb-inspect")]
pub(crate) fn create_digest(
    submission: &str,
    text: &str,
    target: &pcb_trial::create::Target,
) -> Result<String> {
    // Rebuild the same typed input used by Send, including the raw text.
    let original = MessageInput {
        submission_id: submission.to_owned(),
        text: text.to_owned(),
        attachments: vec![],
        files: vec![],
        file_action: None,
        source_context: Some(pcb_trial::create::blank_context()),
        local_initial: None,
        pcb_trial: None,
        pocket_create: Some(target.clone()),
    };
    Ok(hash(&serde_json::to_vec(&original)?))
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct AttachmentInput {
    id: String,
    preview_id: String,
    source: Source,
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
enum Source {
    Annotation {
        annotation_id: String,
        #[serde(default)]
        view: ModelView,
    },
    EdgeLoop {
        loop_id: String,
        edge_id: String,
        #[serde(default)]
        view: ModelView,
    },
    ViewInk {
        drawing: InkTool,
        points: Vec<[f64; 2]>,
        aspect: f64,
        frame: InkFrame,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        text: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        anchors: Option<Vec<Option<InkAnchor>>>,
    },
    SectionContour {
        section_id: String,
        revision: u64,
        name: String,
        plane: DisplayPlane,
        view: SectionCamera,
        brep_sha256: String,
        edge_ordinal: u64,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        endpoint: Option<SectionEndpoint>,
    },
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum InkTool {
    Lasso,
    Brush,
    Text,
    Arrow,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
enum InkAnchor {
    Model {
        reference: GeometryReference,
    },
    Section {
        edge_ordinal: u64,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        endpoint: Option<SectionEndpoint>,
    },
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
enum InkFrame {
    Model {
        pose: ModelCamera,
        glb_sha256: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        hidden_parts: Option<Vec<String>>,
    },
    Section {
        section_id: String,
        revision: u64,
        name: String,
        plane: DisplayPlane,
        view: SectionCamera,
        brep_sha256: String,
    },
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum SectionEndpoint {
    Start,
    End,
}

type Point = [f64; 3];

#[derive(Default, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct ModelView {
    pose: Option<ModelCamera>,
    point: Option<Point>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct ModelCamera {
    position: Point,
    target: Point,
    zoom: f64,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct SectionCamera {
    x: f64,
    y: f64,
    zoom: f64,
    flipped: bool,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct DisplayPlane {
    origin: Point,
    normal: Point,
    horizontal_axis: Point,
    vertical_axis: Point,
}

fn dot(a: Point, b: Point) -> f64 {
    a.into_iter().zip(b).map(|(a, b)| a * b).sum()
}

impl DisplayPlane {
    fn validate(&self) -> Result<()> {
        let [n, u, v] = [self.normal, self.horizontal_axis, self.vertical_axis];
        let [a, b, c] = n;
        let [x, y, z] = u;
        let cross = [b * z - c * y, c * x - a * z, a * y - b * x];
        if [n, u, v]
            .iter()
            .any(|axis| (dot(*axis, *axis) - 1.0).abs() > 1e-7)
            || dot(n, u).abs() > 1e-7
            || (dot(cross, v) - 1.0).abs() > 1e-7
        {
            return Err(Error::invalid(
                "The section display frame must be orthonormal",
            ));
        }
        Ok(())
    }
}

impl ModelView {
    fn validate(&self) -> Result<()> {
        if let Some(pose) = &self.pose {
            pose.validate()?;
        }
        Ok(())
    }
}

impl ModelCamera {
    fn validate(&self) -> Result<()> {
        if !(0.2..=14.0).contains(&self.zoom) || self.position == self.target {
            return Err(Error::invalid("Invalid model camera"));
        }
        Ok(())
    }
}

fn valid_digest(digest: &str) -> bool {
    digest.len() == 64 && digest.bytes().all(|value| value.is_ascii_hexdigit())
}

impl InkFrame {
    fn validate(&self) -> Result<()> {
        match self {
            Self::Model {
                pose,
                glb_sha256,
                hidden_parts,
            } => {
                pose.validate()?;
                if !valid_digest(glb_sha256) {
                    return Err(Error::invalid("Invalid model digest"));
                }
                if hidden_parts.as_ref().is_some_and(|parts| {
                    parts.len() > 128 || parts.iter().collect::<HashSet<_>>().len() != parts.len()
                }) {
                    return Err(Error::invalid("Invalid hidden part inventory"));
                }
            }
            Self::Section {
                plane,
                view,
                name,
                brep_sha256,
                ..
            } => {
                plane.validate()?;
                if !(0.4..=8.0).contains(&view.zoom)
                    || name.trim().is_empty()
                    || name.len() > 256
                    || !valid_digest(brep_sha256)
                {
                    return Err(Error::invalid("Invalid ink section frame"));
                }
            }
        }
        Ok(())
    }
}

pub(crate) fn session_exists(conn: &Connection, sid: &str) -> Result<()> {
    if !conn.query_row(
        "SELECT EXISTS (SELECT 1 FROM sessions WHERE id=?1)",
        [sid],
        |row| row.get::<_, bool>(0),
    )? {
        return Err(Error::missing());
    }
    Ok(())
}

fn message(row: &Row<'_>, sid: &str) -> rusqlite::Result<Value> {
    Ok(json!({
        "id": row.get::<_, i64>(0)?, "session_id": sid,
        "submission_id": row.get::<_, String>(1)?, "text": row.get::<_, String>(2)?,
        "role": "user", "attachments": parse(row.get(3)?)?
    }))
}

fn decorate(conn: &Connection, record: Value) -> Result<Value> {
    let record = message_source::decorate(conn, record)?;
    #[cfg(feature = "pcb-inspect")]
    let record = {
        let mut message = record;
        pcb_trial::decorate_receipt(conn, &mut message)?;
        message
    };
    message_files::decorate(conn, record)
}

pub(crate) fn submission_conflict() -> Error {
    Error::new(
        409,
        "submission_conflict",
        "Submission ID already belongs to different content",
    )
}

pub(crate) fn existing(
    conn: &Connection,
    sid: &str,
    submission: &str,
    digest: &str,
) -> Result<Option<Value>> {
    let existing = conn
        .query_row(
            "SELECT id,submission_id,text,attachments,request_sha256 FROM conversation_messages
         WHERE session_id=?1 AND submission_id=?2",
            params![sid, submission],
            |row| Ok((message(row, sid)?, row.get::<_, String>(4)?)),
        )
        .optional()?;
    match existing {
        Some((_, stored)) if stored != digest => Err(submission_conflict()),
        Some((record, _)) => Ok(Some(decorate(conn, record)?)),
        // Check before freezing attachments and again in the writer. Stripping
        // pcb_trial must not free a charged ID, even after switching binaries
        // to a build without the selected CAD feature.
        None if conn.query_row(
            "SELECT EXISTS(SELECT 1 FROM selected_provider_calls
             WHERE session_id=?1 AND submission_id=?2 AND request_sha256<>?3)",
            params![sid, submission, digest],
            |row| row.get::<_, bool>(0),
        )? =>
        {
            Err(submission_conflict())
        }
        None => Ok(None),
    }
}

pub(crate) fn list(store: &Store, sid: &str, after: i64) -> Result<Vec<Value>> {
    if after < 0 {
        return Err(Error::invalid("after must be nonnegative"));
    }
    let conn = store.connection()?;
    session_exists(&conn, sid)?;
    let mut stmt = conn.prepare(
        "SELECT id,submission_id,text,attachments FROM conversation_messages
         WHERE session_id=?1 AND id>?2 ORDER BY id LIMIT ?3",
    )?;
    stmt.query_map(params![sid, after, PAGE_SIZE], |row| message(row, sid))?
        .collect::<std::result::Result<Vec<_>, _>>()?
        .into_iter()
        .map(|record| decorate(&conn, record))
        .collect()
}

pub(crate) fn saved_attachment(
    conn: &Connection,
    sid: &str,
    message_id: i64,
    attachment_id: &str,
) -> Result<Value> {
    let attachments = conn
        .query_row(
            "SELECT attachments FROM conversation_messages WHERE session_id=?1 AND id=?2",
            params![sid, message_id],
            |row| parse(row.get(0)?),
        )
        .optional()?
        .ok_or_else(Error::missing)?;
    let attachments: Vec<Value> = serde_json::from_value(attachments)?;
    attachments
        .into_iter()
        .find(|item| item["id"] == attachment_id)
        .ok_or_else(|| Error::reference("Attachment is absent from the saved message"))
}

fn validate_ink(
    drawing: &InkTool,
    points: &[[f64; 2]],
    aspect: f64,
    text: Option<&str>,
    anchors: Option<&[Option<InkAnchor>]>,
) -> Result<()> {
    let count = match drawing {
        InkTool::Text => 1..=1,
        InkTool::Arrow => 2..=2,
        InkTool::Lasso => 3..=1024,
        InkTool::Brush => 2..=1024,
    };
    if !count.contains(&points.len())
        || !(0.05..=20.0).contains(&aspect)
        || points
            .iter()
            .flatten()
            .any(|value| !(0.0..=1.0).contains(value))
        || (points.len() > 1 && points.iter().all(|point| *point == points[0]))
    {
        return Err(Error::invalid("Invalid normalized ink stroke"));
    }
    let valid_text = match drawing {
        InkTool::Text => text.is_some_and(|value| !value.trim().is_empty() && value.len() <= 2048),
        _ => text.is_none(),
    };
    if !valid_text {
        return Err(Error::invalid(
            "Text marks require 1–2048 bytes of nonblank plain text",
        ));
    }
    if let Some(anchors) = anchors
        && (!matches!(drawing, InkTool::Text | InkTool::Arrow)
            || points.len() != anchors.len()
            || !anchors.iter().any(Option::is_some))
    {
        return Err(Error::invalid(
            "Ink anchor slots must match the marked positions",
        ));
    }
    Ok(())
}

fn validate_input(input: &MessageInput) -> Result<()> {
    if Uuid::parse_str(&input.submission_id).is_err()
        || input.text.len() > 32_768
        || input.files.len() > 1
        || input.attachments.len() + input.files.len() > MAX_ATTACHMENTS
        || (input.text.trim().is_empty() && input.attachments.is_empty() && input.files.is_empty())
    {
        return Err(Error::invalid(
            "Supply a submission UUID, up to 32 KiB of text, and up to 16 attachments including at most one file",
        ));
    }
    if input.local_initial.is_some()
        && (!input.files.is_empty()
            || !input.attachments.is_empty()
            || input
                .source_context
                .as_ref()
                .is_none_or(|c| c.base_preview_id.is_some() || c.source_commit_id.is_some()))
    {
        return Err(Error::invalid(
            "本地首件需要空白建模目标和纯文字，不能附带文件或选区。",
        ));
    }
    if input.file_action.is_some() {
        if input.files.len() != 1
            || !input.attachments.is_empty()
            || input.local_initial.is_some()
            || input.source_context.as_ref().is_none_or(|c| {
                c.base_preview_id.is_some()
                    || c.source_commit_id.is_some()
                    || c.clarification_of.is_some()
                    || c.expected_input_revision != 0
            })
        {
            return Err(Error::invalid(
                "请在空白会话单独导入 FCStd 或构建 model.py，不能指定父版或选区。",
            ));
        }
    } else if !input.files.is_empty() && input.source_context.is_some() {
        return Err(Error::invalid(
            "File messages cannot dispatch a source request",
        ));
    }
    let mut ids = HashSet::new();
    for attachment in &input.attachments {
        if attachment.id.trim().is_empty()
            || attachment.id.len() > 256
            || !ids.insert(&attachment.id)
        {
            return Err(Error::invalid(
                "Attachment IDs must be nonblank and unique within the message",
            ));
        }
        match &attachment.source {
            Source::Annotation { view, .. } | Source::EdgeLoop { view, .. } => view.validate()?,
            Source::ViewInk {
                drawing,
                points,
                aspect,
                frame,
                text,
                anchors,
            } => {
                validate_ink(
                    drawing,
                    points,
                    *aspect,
                    text.as_deref(),
                    anchors.as_deref(),
                )?;
                frame.validate()?;
            }
            Source::SectionContour {
                plane,
                view,
                name,
                edge_ordinal,
                ..
            } => {
                plane.validate()?;
                if !(0.4..=8.0).contains(&view.zoom)
                    || name.trim().is_empty()
                    || name.len() > 256
                    || *edge_ordinal == 0
                {
                    return Err(Error::invalid(
                        "Invalid section name, camera or curve ordinal",
                    ));
                }
            }
        }
    }
    Ok(())
}

fn ensure_previews(conn: &Connection, sid: &str, input: &MessageInput) -> Result<()> {
    for attachment in &input.attachments {
        let owned = conn.query_row(
            "SELECT EXISTS (SELECT 1 FROM previews WHERE id=?1 AND session_id=?2)",
            params![attachment.preview_id, sid],
            |row| row.get::<_, bool>(0),
        )?;
        if !owned {
            return Err(Error::reference(
                "Attachment preview must belong to the message session",
            ));
        }
    }
    Ok(())
}

fn annotation(store: &Store, pid: &str, annotation_id: &str) -> Result<Value> {
    store.connection()?.query_row(
        "SELECT reference,text FROM annotations WHERE id=?1 AND preview_id=?2",
        params![annotation_id, pid],
        |row| Ok(json!({"id": annotation_id, "reference": parse(row.get(0)?)?, "text": row.get::<_, String>(1)?})),
    ).optional()?.ok_or_else(|| Error::reference("Annotation does not belong to the attachment preview"))
}

fn worker(worker: &Option<Arc<CadWorker>>) -> Result<&CadWorker> {
    worker
        .as_deref()
        .ok_or_else(|| Error::new(503, "cad_unavailable", "CAD worker is not configured"))
}

async fn exact_section(
    store: Arc<Store>,
    cad: &Option<Arc<CadWorker>>,
    pid: &str,
    section_id: &str,
    revision: u64,
    plane: &DisplayPlane,
    digest: &str,
) -> Result<Value> {
    let mut reply = worker(cad)?
        .query(
            store,
            pid.to_owned(),
            CadReviewInput::Section {
                section_id: section_id.to_owned(),
                revision,
                origin_mm: plane.origin,
                normal: plane.normal,
            },
        )
        .await?;
    let mut result = reply["result"].take();
    if result["brep"]["sha256"] != digest {
        return Err(Error::reference(
            "Section geometry no longer matches the captured result",
        ));
    }
    // Retain the kernel-produced drawing, without a duplicate binary BREP.
    result["brep"]
        .as_object_mut()
        .expect("verified BREP digest")
        .remove("data_base64");
    Ok(result)
}

fn has_section_edge(section: &Value, ordinal: u64, endpoint: Option<&SectionEndpoint>) -> bool {
    section["edges"].as_array().is_some_and(|edges| {
        edges.iter().any(|edge| {
            edge["brep_edge_ordinal"] == ordinal && (endpoint.is_none() || edge["closed"] == false)
        })
    })
}

fn model_ink_anchors(
    store: &Store,
    pid: &str,
    anchors: Vec<Option<InkAnchor>>,
) -> Result<Vec<Value>> {
    anchors.into_iter().map(|anchor| match anchor {
        None => Ok(Value::Null),
        Some(InkAnchor::Model { reference }) => {
            let resolved = store.resolve_reference(pid, reference)?;
            Ok(json!({"kind":"model", "reference":resolved["api_reference"], "cad_reference":resolved["cad_reference"]}))
        }
        _ => Err(Error::reference("Model ink requires a model anchor")),
    }).collect()
}

fn section_ink_anchors(section: &Value, anchors: &[Option<InkAnchor>]) -> Result<Value> {
    for anchor in anchors.iter().flatten() {
        match anchor {
            InkAnchor::Section {
                edge_ordinal,
                endpoint,
            } if has_section_edge(section, *edge_ordinal, endpoint.as_ref()) => {}
            _ => {
                return Err(Error::reference(
                    "Ink anchor is not present in the captured section",
                ));
            }
        }
    }
    Ok(json!(anchors))
}

async fn freeze(
    store: Arc<Store>,
    cad: &Option<Arc<CadWorker>>,
    attachment: &AttachmentInput,
) -> Result<Value> {
    let pid = &attachment.preview_id;
    let source = match &attachment.source {
        Source::Annotation {
            annotation_id,
            view,
        } => {
            let stored = {
                let (pid, id) = (pid.clone(), annotation_id.clone());
                run(store, move |store| annotation(store, &pid, &id)).await?
            };
            json!({"kind":"annotation", "annotation":stored, "view":view})
        }
        Source::EdgeLoop {
            loop_id,
            edge_id,
            view,
        } => {
            let reply = worker(cad)?
                .query(
                    store,
                    pid.clone(),
                    CadReviewInput::EdgeLoops {
                        edge: Some(GeometryReference {
                            preview_id: pid.clone(),
                            kind: EntityKind::Edge,
                            entity_id: edge_id.clone(),
                        }),
                        face: None,
                    },
                )
                .await?;
            let ring = reply["result"]["candidates"]
                .as_array()
                .and_then(|items| items.iter().find(|item| item["loop_id"] == *loop_id))
                .ok_or_else(|| {
                    Error::reference("Closed edge loop does not belong to the attachment preview")
                })?;
            json!({"kind":"edge_loop", "ring":ring, "view":view})
        }
        Source::ViewInk {
            drawing,
            points,
            aspect,
            frame,
            text,
            anchors,
        } => {
            let mut ink = json!({"kind":"view_ink", "drawing":drawing, "points":points, "aspect":aspect, "frame":frame});
            if let Some(text) = text {
                ink["text"] = json!(text);
            }
            match frame {
                InkFrame::Model {
                    glb_sha256,
                    hidden_parts,
                    ..
                } => {
                    let (pid, digest, anchors, hidden) = (
                        pid.clone(),
                        glb_sha256.clone(),
                        anchors.clone(),
                        hidden_parts.clone(),
                    );
                    let resolved = run(store, move |store| {
                        let exists = store.connection()?.query_row(
                            "SELECT EXISTS(SELECT 1 FROM snapshot_artifacts WHERE preview_id=?1 AND name='model.glb' AND sha256=?2)",
                            params![pid,digest], |row| row.get::<_, bool>(0),
                        )?;
                        if !exists {
                            return Err(Error::reference("Ink model digest does not belong to the attachment preview"));
                        }
                        if let Some(hidden) = hidden.filter(|parts| !parts.is_empty()) {
                            let preview = store.preview(&pid)?;
                            if !preview["geometry_refs"].as_array().is_some_and(|refs| hidden.iter().all(|id| {
                                refs.iter().any(|reference| reference["kind"] == "part" && reference["entity_id"] == *id)
                            })) {
                                return Err(Error::reference("A hidden part does not belong to the captured model"));
                            }
                        }
                        anchors.map(|anchors| model_ink_anchors(store, &pid, anchors)).transpose()
                    }).await?;
                    if let Some(resolved) = resolved {
                        ink["anchors"] = json!(resolved);
                    }
                }
                InkFrame::Section {
                    section_id,
                    revision,
                    plane,
                    brep_sha256,
                    ..
                } => {
                    let section =
                        exact_section(store, cad, pid, section_id, *revision, plane, brep_sha256)
                            .await?;
                    if let Some(anchors) = anchors {
                        ink["anchors"] = section_ink_anchors(&section, anchors)?;
                    }
                    ink["section"] = section;
                }
            }
            ink
        }
        Source::SectionContour {
            section_id,
            revision,
            name,
            plane,
            view,
            brep_sha256,
            edge_ordinal,
            endpoint,
        } => {
            let result =
                exact_section(store, cad, pid, section_id, *revision, plane, brep_sha256).await?;
            if !has_section_edge(&result, *edge_ordinal, endpoint.as_ref()) {
                return Err(Error::reference(
                    "Selected contour does not match the captured result",
                ));
            }
            let mut capture = json!({"kind":"section_contour", "name":name, "plane":plane, "view":view,
                "section_id":section_id, "revision":revision, "brep_sha256":brep_sha256,
                "edge_ordinal":edge_ordinal, "section":result});
            if let Some(endpoint) = endpoint {
                capture["endpoint"] = json!(endpoint);
            }
            capture
        }
    };
    Ok(json!({"id":attachment.id, "preview_id":pid, "source":source}))
}

#[cfg(feature = "pcb-inspect")]
pub(crate) async fn send_trial(
    store: Arc<Store>,
    cad: Option<Arc<CadWorker>>,
    sid: String,
    input: MessageInput,
    host: Option<Arc<pcb_trial::Host>>,
    provider: Option<Provider>,
    headers: axum::http::HeaderMap,
) -> Result<(bool, Value)> {
    let digest = hash(&serde_json::to_vec(&input)?);
    // A duplicate waits only on its detached leader. Check the durable
    // answer (including a stranded call) before consulting credentials.
    let _leader = match &host {
        Some(host) => host.enter(&sid, &input.submission_id, &digest).await?,
        None => None,
    };
    let replay = {
        let (sid, submission, digest) = (sid.clone(), input.submission_id.clone(), digest.clone());
        run(store.clone(), move |store| {
            let conn = store.connection()?;
            session_exists(&conn, &sid)?;
            let receipt = existing(&conn, &sid, &submission, &digest)?;
            if receipt.is_none() {
                selected::previous(&conn, &sid, &submission, &digest)?;
            }
            Ok(receipt)
        })
        .await?
    };
    if let Some(record) = replay {
        if let Some(target) = &input.pocket_create {
            target.verify_record(&record, &input.text)?;
        }
        if let Some(host) = &host {
            host.replay(&input.submission_id, &record);
        }
        return Ok((false, record));
    }
    validate_input(&input)?;
    let host = host
        .as_ref()
        .filter(|h| h.available())
        .ok_or_else(pcb_trial::unavailable)?;
    let selection = host.authorize(&sid, provider.as_ref(), &headers)?;
    drop(headers);
    if let Some(target) = input.pocket_create {
        if input.pcb_trial.is_some()
            || !input.files.is_empty()
            || !input.attachments.is_empty()
            || create_digest(&input.submission_id, &input.text, &target)? != digest
        {
            return Err(Error::invalid(
                "Create requires only text and a blank source context",
            ));
        }
        return pcb_trial::create::send(
            store,
            host,
            selection.ok_or_else(pcb_trial::agent::disabled)?,
            pcb_trial::create::Turn {
                sid,
                submission: input.submission_id,
                text: input.text,
                target,
                digest,
            },
        )
        .await;
    }
    let target = input.pcb_trial.as_ref().ok_or_else(Error::missing)?;
    let context = input.source_context.as_ref().ok_or_else(pcb_trial::stale)?;
    if !input.files.is_empty() || context.clarification_of.is_some() {
        return Err(pcb_trial::stale());
    }
    let attachments = match (target.inherits_pick(), input.attachments.as_slice()) {
        (false, [a])
            if matches!(&a.source, Source::Annotation { view, .. } if view.point.is_some())
                && context.base_preview_id.as_ref() == Some(&a.preview_id) =>
        {
            vec![freeze(store.clone(), &cad, a).await?]
        }
        (true, []) => vec![],
        _ => {
            return Err(Error::reference(
                "Select one saved face, or reply without a new pick",
            ));
        }
    };
    let trial = host
        .prepare(
            store.clone(),
            worker(&cad)?,
            &sid,
            pcb_trial::Turn {
                submission: target,
                context,
                selected: attachments.first(),
                text: &input.text,
                id: &input.submission_id,
            },
            selection.as_ref(),
        )
        .await?;
    let prepared = PreparedMessage {
        sid,
        input: Arc::new(input),
        digest,
        attachments,
        received: None,
        trial: Some(trial),
    };
    let saved = if let Some(selection) = selection {
        let (mut prepared, call, inquiry) = run(store.clone(), move |s| {
            let trial = prepared.trial.as_ref().ok_or_else(pcb_trial::unavailable)?;
            let input = &prepared.input;
            let call = selected::Call::new(
                selection,
                &prepared.sid,
                &input.submission_id,
                &trial.request,
                &prepared.digest,
            );
            let inquiry = trial.reserve(
                s,
                &prepared.sid,
                input.pcb_trial.as_ref().ok_or_else(Error::missing)?,
                &input.text,
                &call,
            )?;
            Ok((prepared, call, inquiry))
        })
        .await?;
        let result = prepared
            .trial
            .as_mut()
            .ok_or_else(pcb_trial::unavailable)?
            .consult(
                &call,
                inquiry,
                store.clone(),
                worker(&cad)?,
                prepared
                    .input
                    .pcb_trial
                    .as_ref()
                    .ok_or_else(Error::missing)?,
            )
            .await;
        run(store, move |s| {
            if let Err(reason) = result {
                return Err(call.fail(s, reason)?);
            }
            match persist_with_remote(
                s,
                prepared,
                MessageAdmission::default(),
                false,
                None,
                Some(&call),
            ) {
                Ok(receipt) => Ok(receipt),
                Err(e) => Err(call.admission_failed(s, e)?),
            }
        })
        .await?
    } else {
        run(store, move |s| {
            persist(s, prepared, MessageAdmission::default())
        })
        .await?
    };
    if saved.0 {
        host.wake();
    }
    Ok(saved)
}

pub(crate) async fn send(
    store: Arc<Store>,
    cad: Option<Arc<CadWorker>>,
    sid: String,
    input: MessageInput,
    supervisor: Option<Arc<AgentSupervisor>>,
) -> Result<(bool, Value)> {
    send_with_remote(store, cad, sid, input, supervisor, None, None).await
}

pub(crate) async fn send_with_remote(
    store: Arc<Store>,
    cad: Option<Arc<CadWorker>>,
    sid: String,
    input: MessageInput,
    supervisor: Option<Arc<AgentSupervisor>>,
    remote: Option<crate::remote_worker::RemoteMode>,
    selected: Option<crate::provider::Selection>,
) -> Result<(bool, Value)> {
    let online = selected.is_some();
    let received = crate::operation_trace::StageClock::start();
    validate_input(&input)?;
    let digest = hash(&serde_json::to_vec(&input)?);
    let submission = input.submission_id.clone();
    let input = Arc::new(input);
    let replay = {
        let (sid, submission, digest, input) = (
            sid.clone(),
            submission.clone(),
            digest.clone(),
            input.clone(),
        );
        run(store.clone(), move |store| {
            let conn = store.connection()?;
            session_exists(&conn, &sid)?;
            ensure_previews(&conn, &sid, &input)?;
            existing(&conn, &sid, &submission, &digest)
        })
        .await?
    };
    if let Some(record) = replay {
        if let Some(supervisor) = supervisor {
            supervisor.follow_message(&record).await?;
        }
        return Ok((false, record));
    }

    // Check only fresh replies, after replay lookup. A changed provider may
    // never receive a saved request or a source window from another generation.
    if supervisor.as_ref().is_some_and(|s| !s.scripted_replay())
        && let Some(question) = input
            .source_context
            .as_ref()
            .and_then(|c| c.clarification_of.as_deref())
        && !selected
            .as_ref()
            .is_some_and(|p| p.can_resume(&sid, question))
    {
        return Err(Error::new(
            409,
            "source_clarification_stale",
            "模型设置已变更或问题已失效，请另发新要求。",
        ));
    }
    let mut attachments = Vec::with_capacity(input.attachments.len());
    let mut bytes = 0;
    for attachment in &input.attachments {
        let frozen = freeze(store.clone(), &cad, attachment).await?;
        bytes += serde_json::to_vec(&frozen)?.len();
        if bytes > MAX_FROZEN_BYTES {
            return Err(Error::invalid("Frozen attachments exceed 1 MiB"));
        }
        attachments.push(frozen);
    }
    let prepared = PreparedMessage {
        sid,
        input,
        digest,
        attachments,
        received: Some(received),
        #[cfg(feature = "pcb-inspect")]
        trial: None,
    };
    if let Some(supervisor) = supervisor {
        supervisor.accept_message(prepared, selected).await
    } else {
        run(store, move |store| {
            persist_with_remote(
                store,
                prepared,
                MessageAdmission::default(),
                online,
                remote.as_ref(),
                #[cfg(feature = "pcb-inspect")]
                None,
            )
        })
        .await
    }
}

pub(crate) struct PreparedMessage {
    pub sid: String,
    input: Arc<MessageInput>,
    digest: String,
    attachments: Vec<Value>,
    received: Option<crate::operation_trace::StageClock>,
    #[cfg(feature = "pcb-inspect")]
    trial: Option<pcb_trial::Prepared>,
}

#[derive(Default, Clone, Copy)]
pub(crate) struct MessageAdmission {
    pub source_enabled: bool,
    pub initial_enabled: bool,
    pub busy: bool,
    pub blocked: bool,
}

pub(crate) fn persist(
    store: &Store,
    prepared: PreparedMessage,
    admission: MessageAdmission,
) -> Result<(bool, Value)> {
    persist_with_remote(
        store,
        prepared,
        admission,
        false,
        None,
        #[cfg(feature = "pcb-inspect")]
        None,
    )
}

pub(crate) fn persist_with_remote(
    store: &Store,
    prepared: PreparedMessage,
    mut admission: MessageAdmission,
    online: bool,
    remote: Option<&crate::remote_worker::RemoteMode>,
    #[cfg(feature = "pcb-inspect")] call: Option<&selected::Call>,
) -> Result<(bool, Value)> {
    let PreparedMessage {
        sid,
        input,
        digest,
        mut attachments,
        received,
        #[cfg(feature = "pcb-inspect")]
        trial,
    } = prepared;
    #[cfg(feature = "pcb-inspect")]
    if input.pocket_create.is_some() {
        return Err(pcb_trial::stale());
    }
    let submission = &input.submission_id;
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    if let Some(record) = existing(&tx, &sid, submission, &digest)? {
        return Ok((false, record));
    }
    #[cfg(feature = "pcb-inspect")]
    if call.is_none() && input.pcb_trial.is_some() {
        selected::previous(&tx, &sid, submission, &digest)?;
    }
    if let Some(context) = &input.source_context
        && let Some(candidate) = &context.correction_of
    {
        if !online
            || remote.is_some()
            || input.local_initial.is_some()
            || !input.files.is_empty()
            || context.clarification_of.is_some()
            || input.text.trim().is_empty()
        {
            return Err(Error::invalid("请在受管会话中单独发送纠偏要求。"));
        }
        #[cfg(feature = "pcb-inspect")]
        if input.pcb_trial.is_some() {
            return Err(Error::invalid("不能把纠偏消息发给试算工具。"));
        }
        crate::provider::source::correction(
            &tx,
            &sid,
            candidate,
            context
                .base_preview_id
                .as_deref()
                .ok_or_else(Error::missing)?,
            context
                .source_commit_id
                .as_deref()
                .ok_or_else(Error::missing)?,
        )?;
    }
    if online
        && remote.is_none()
        && let Some(context) = input.source_context.as_ref()
        && let Some(question) = context.clarification_of.as_deref()
    {
        let added = message_source::bind_answer(&tx, &sid, question, context, &mut attachments)?;
        if input.text.trim().is_empty() && added == 0 {
            return Err(Error::invalid("请补充文字或勾选新标注。"));
        }
    }
    let frozen = serde_json::to_string(&attachments)?;
    let initial_decision = remote.and_then(|mode| mode.initial_decision.as_deref());
    if input.local_initial.is_some()
        && (online || initial_decision.is_some() || !remote.is_some_and(|mode| mode.local_initial))
    {
        return Err(message_source::local_unavailable());
    }
    if initial_decision.is_some() || (online && remote.is_some()) {
        admission.initial_enabled = true;
        admission.source_enabled = online;
        admission.blocked = crate::remote_worker::pending(&tx, &sid)?;
    }
    ensure_previews(&tx, &sid, &input)?;
    tx.execute(
        "INSERT INTO conversation_messages(session_id,submission_id,request_sha256,text,attachments)
         VALUES (?1,?2,?3,?4,?5)",
        params![sid, submission, digest, input.text, frozen],
    )?;
    let record = json!({"id":tx.last_insert_rowid(), "session_id":sid,
        "submission_id":submission, "role":"user", "text":input.text, "attachments":attachments});
    #[cfg(feature = "pcb-inspect")]
    if let Some(target) = &input.pcb_trial {
        trial.ok_or_else(pcb_trial::unavailable)?.accept(
            store,
            &tx,
            &sid,
            &record,
            target.clone(),
        )?;
        let record = decorate(&tx, record)?;
        if let Some(call) = call {
            call.commit(tx, record["id"].as_i64().ok_or_else(Error::missing)?)?;
        } else {
            tx.commit()?;
        }
        return Ok((true, record));
    }
    if let Some(recipe) = input.local_initial.as_deref() {
        let context = input.source_context.as_ref().ok_or_else(Error::missing)?;
        message_source::accept_local(store, &tx, &sid, &record, context, recipe)?;
    } else if let Some(file) = input.files.first() {
        let data = message_files::bind(&tx, &sid, submission, file)?;
        if let Some(action) = &input.file_action {
            let context = input.source_context.as_ref().ok_or_else(Error::missing)?;
            message_source::accept_file(
                store,
                &tx,
                &sid,
                &record,
                context,
                admission,
                file.resolve(action, data)?,
            )?;
        }
    } else if let Some(context) = &input.source_context {
        if online && remote.is_none() {
            message_source::accept_managed(store, &tx, &sid, &record, context, admission)?;
        } else {
            message_source::accept(store, &tx, &sid, &record, context, admission, remote)?;
        }
    } else if admission.initial_enabled && !online {
        // Only local decision paths can follow a legacy receipt. Online
        // dispatch and recovery both require a frozen source_context.
        message_source::accept_legacy_initial(store, &tx, &sid, &record, admission.blocked)?;
    }
    if let Some(executable) = initial_decision {
        crate::remote_worker::freeze_initial(
            store,
            &tx,
            &sid,
            record["id"].as_i64().unwrap(),
            executable,
        )?;
    }
    let record = decorate(&tx, record)?;
    if let Some(clock) = received {
        crate::operation_trace::admit(
            &tx,
            &sid,
            record["id"].as_i64().ok_or_else(Error::missing)?,
            &clock,
        )?;
    }
    tx.commit()?;
    Ok((true, record))
}

#[tokio::test]
async fn selected_responses_reserved_id_cannot_be_reused_for_ordinary_chat() -> Result<()> {
    // Run under both feature sets: a restart into an ordinary worker still
    // sees the original durable reservation, without needing any CAD service.
    let dir = tempfile::tempdir().unwrap();
    let store = Arc::new(Store::open(dir.path().into())?);
    let sid = store.create_session()?["id"].as_str().unwrap().to_owned();
    let id = Uuid::new_v4().to_string();
    store.connection()?.execute(
        "INSERT INTO selected_provider_calls
         (session_id,submission_id,request_sha256,request_id,generation_sha256,preceding_message_id)
         VALUES (?1,?2,?3,?4,?5,0)",
        params![
            sid,
            id,
            hash(b"original trial"),
            Uuid::new_v4().to_string(),
            hash(b"generation")
        ],
    )?;
    let stripped = serde_json::from_value(json!({
        "submission_id":id, "text":"这是普通消息", "attachments":[]
    }))?;
    let err = send(store.clone(), None, sid.clone(), stripped, None)
        .await
        .unwrap_err();
    assert_eq!((err.status, err.code), (409, "submission_conflict"));
    assert!(list(&store, &sid, 0)?.is_empty());
    Ok(())
}

#[cfg(all(test, feature = "pcb-inspect"))]
pub(crate) fn save_projected_trial(
    store: &Store,
    sid: &str,
    input: MessageInput,
    attachment: Value,
    trial: pcb_trial::Prepared,
    call: &selected::Call,
) -> Result<Value> {
    validate_input(&input)?;
    let prepared = PreparedMessage {
        sid: sid.to_owned(),
        digest: hash(&serde_json::to_vec(&input)?),
        input: Arc::new(input),
        attachments: vec![attachment],
        received: None,
        trial: Some(trial),
    };
    let (created, receipt) = persist_with_remote(
        store,
        prepared,
        MessageAdmission::default(),
        false,
        None,
        Some(call),
    )?;
    assert!(created);
    Ok(receipt)
}

#[cfg(test)]
mod initial_message_tests {
    use super::*;
    use crate::{
        contract::{ClarificationNeed, FinishAttempt, Outcome},
        project_dialogue::{ProjectAction, ProjectDecisionInput, ProjectDialogue},
        source_edit::BuildSource,
    };

    fn enabled() -> MessageAdmission {
        MessageAdmission {
            source_enabled: true,
            initial_enabled: true,
            ..Default::default()
        }
    }
    fn body(revision: i64, text: &str) -> Value {
        json!({"submission_id":Uuid::new_v4().to_string(), "text":text, "attachments":[],
            "source_context":{"base_preview_id":null,"source_commit_id":null,"expected_input_revision":revision}})
    }
    fn save(
        store: &Store,
        sid: &str,
        body: Value,
        admission: MessageAdmission,
    ) -> Result<(bool, Value)> {
        let input: MessageInput = serde_json::from_value(body)?;
        validate_input(&input)?;
        persist(
            store,
            PreparedMessage {
                received: None,
                #[cfg(feature = "pcb-inspect")]
                trial: None,
                sid: sid.into(),
                digest: hash(&serde_json::to_vec(&input)?),
                input: Arc::new(input),
                attachments: vec![],
            },
            admission,
        )
    }
    fn setup() -> (tempfile::TempDir, Store, String) {
        let data = tempfile::tempdir().unwrap();
        let store = Store::open(data.path().into()).unwrap();
        let sid = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        (data, store, sid)
    }
    fn aid(record: &Value) -> &str {
        record["source_dispatch"]["attempt_id"].as_str().unwrap()
    }
    fn create(revision: i64, diameter: &str) -> ProjectDecisionInput {
        serde_json::from_str(&format!(r#"{{"input_revision":{revision},"decision":{{"create":{{"dimensions":{{"side_mm":40.50,"thickness_mm":4,"hole_diameter_mm":{diameter}}}}}}}}}"#)).unwrap()
    }

    #[tokio::test]
    async fn local_initial_in_regular_chat_binds_the_question_and_queues_once() {
        async fn checked(request: reqwest::RequestBuilder, status: u16) -> Value {
            let response = request.send().await.unwrap();
            let code = response.status().as_u16();
            let result: Value = response.json().await.unwrap();
            assert_eq!(code, status, "{result}");
            result
        }
        let (_data, store, standalone) = setup();
        let store = Arc::new(store);
        let _owner = store.start_single_worker().unwrap();
        let app = crate::api::router_with_remote_worker(store.clone(), None);
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}/v1", listener.local_addr().unwrap());
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let http = reqwest::Client::builder().no_proxy().build().unwrap();
        let project = || {
            http.post(format!("{url}/projects")).json(&json!({
                "submission_id":Uuid::new_v4().to_string(),"start":{"kind":"blank"}
            }))
        };
        let first = checked(project(), 201).await;
        let sid = first["default_session_id"].as_str().unwrap();
        let session = format!("{url}/sessions/{sid}");
        let send = |input: &Value| http.post(format!("{session}/messages")).json(input);
        let mut request = body(0, "做一个方垫片，边长40毫米，厚4毫米，中心开通孔");
        request["local_initial"] = json!("square-washer-v1");
        assert_eq!(
            checked(http.get(&session), 200).await["local_initial_available"],
            true
        );
        checked(
            http.post(format!("{url}/sessions/{standalone}/messages"))
                .json(&request),
            409,
        )
        .await;
        checked(send(&request).header("x-provider-version", "conflict"), 409).await;
        let mut wrong = request.clone();
        wrong["local_initial"] = json!("other");
        checked(send(&wrong), 422).await;
        wrong["local_initial"] = Value::Null;
        checked(send(&wrong), 422).await;
        wrong = request.clone();
        wrong["source_context"]["base_preview_id"] = json!("nonempty");
        checked(send(&wrong), 422).await;
        wrong = request.clone();
        wrong["attachments"] = json!([{"id":"a","preview_id":"x",
            "source":{"kind":"annotation","annotation_id":"y"}}]);
        checked(send(&wrong), 422).await;
        wrong = request.clone();
        wrong["text"] = json!("做一个方垫片，边长40毫米，厚4毫米，孔径8毫米，另开槽");
        checked(send(&wrong), 422).await;
        let ask = checked(send(&request), 201).await;
        let mut switched = request.clone();
        switched.as_object_mut().unwrap().remove("local_initial");
        checked(send(&switched), 409).await;
        assert_eq!(ask["source_dispatch"]["decision"], "local_initial");
        assert_eq!(
            ask["source_dispatch"]["missing"],
            json!(["hole_diameter_mm"])
        );
        let attempt = checked(http.get(format!("{url}/attempts/{}", aid(&ask))), 200).await;
        assert_eq!(attempt["state"], "awaiting_input");
        assert_eq!(
            attempt["initial_project"]["clarification"]["message"],
            "请补充中心通孔的孔径（毫米）。"
        );
        let worker = Uuid::new_v4().to_string();
        let claim = || {
            http.post(format!("{url}/worker/jobs/claim"))
                .json(&json!({"worker_id":worker}))
        };
        assert!(checked(claim(), 200).await["job"].is_null());

        let mut answer = body(1, "8毫米");
        answer["local_initial"] = request["local_initial"].clone();
        checked(send(&answer), 409).await;
        answer["source_context"]["clarification_of"] = json!(aid(&ask));
        let mut stale = answer.clone();
        stale["source_context"]["expected_input_revision"] = json!(0);
        checked(send(&stale), 409).await;
        let other = checked(project(), 201).await;
        let other = other["default_session_id"].as_str().unwrap();
        let elsewhere = |input: &Value| {
            http.post(format!("{url}/sessions/{other}/messages"))
                .json(input)
        };
        checked(elsewhere(&request), 201).await;
        checked(elsewhere(&answer), 409).await;

        let receipt = checked(send(&answer), 201).await;
        assert_eq!(receipt["source_context"], answer["source_context"]);
        assert_eq!(receipt["source_dispatch"]["status"], "accepted");
        let job = checked(claim(), 200).await;
        assert_eq!(job["job"]["attempt_id"], aid(&receipt));
        assert_eq!(job["job"]["kind"], "initial_square_washer");
        assert_eq!(
            job["job"]["frozen_project"],
            json!({"command":"create_cad_source_project",
            "parameter_schema":crate::source_project::WASHER_PROFILE,
            "side_mm":40,"thickness_mm":4,"hole_diameter_mm":8})
        );
        assert_eq!(checked(send(&answer), 200).await, receipt);
        assert_eq!(checked(send(&request), 200).await, ask);
        answer["text"] = json!("9毫米");
        checked(send(&answer), 409).await;
        assert_eq!(list(&store, sid, 0).unwrap(), vec![ask, receipt]);
        assert_eq!(
            store
                .connection()
                .unwrap()
                .query_row("SELECT count(*) FROM remote_worker_jobs", [], |row| row
                    .get::<_, i64>(0))
                .unwrap(),
            1
        );
        server.abort();
    }

    #[test]
    fn file_versions_never_start_legacy_initial_or_survive_a_failed_bind_as_sent() {
        let (_data, store, sid) = setup();
        let stage = |expired: bool, corrupt: bool| {
            let key = Uuid::new_v4().to_string();
            let version = Uuid::new_v4().to_string();
            let data = b"opaque";
            let sha = if corrupt { hash(b"broken") } else { hash(data) };
            store.connection().unwrap().execute(
                "INSERT INTO conversation_files(session_id,file_id,version,sha256,byte_length,content,expires_at)
                 VALUES(?1,?2,?3,?4,?5,?6,unixepoch()+?7)",
                 params![sid,key,version,sha,data.len(),data,if expired {-1} else {60}]).unwrap();
            json!({"submission_id":Uuid::new_v4().to_string(),"text":"做个方垫片","attachments":[],
                "files":[{"session_id":sid,"file_id":key,"version":version,"sha256":sha,
                          "byte_length":data.len(),"media_type":"model/step"}]})
        };
        for (expired, corrupt, status) in [(true, false, 422), (false, true, 500)] {
            let rejected = save(&store, &sid, stage(expired, corrupt), enabled()).unwrap_err();
            assert_eq!(rejected.status, status);
            assert!(list(&store, &sid, 0).unwrap().is_empty());
        }
        let input = stage(false, false);
        let (created, record) = save(&store, &sid, input.clone(), enabled()).unwrap();
        assert!(created);
        assert_eq!(input["files"], record["files"]);
        assert!(
            message_source::dispatched_attempt(&store, &record)
                .unwrap()
                .is_none()
        );
        assert_eq!(store.session(&sid).unwrap()["input_revision"], 0);
        assert_eq!(
            save(&store, &sid, input, enabled()).unwrap(),
            (false, record)
        );
        let bound: i64 = store
            .connection()
            .unwrap()
            .query_row(
                "SELECT count(*) FROM conversation_files WHERE submission_id IS NOT NULL",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(bound, 1);
    }

    #[test]
    fn web_null_target_receipt_is_atomic_and_immutable() {
        let (_data, store, sid) = setup();
        let input = body(0, "做个方垫片");
        let first = save(&store, &sid, input.clone(), enabled()).unwrap();
        assert!(first.0);
        assert_eq!(first.1["source_context"], input["source_context"]);
        assert_eq!(
            first.1["source_dispatch"],
            json!({"status":"accepted","attempt_id":aid(&first.1),"base_preview_id":null,"source_commit_id":null})
        );
        let repeat = save(&store, &sid, input, MessageAdmission::default()).unwrap();
        assert!(!repeat.0);
        assert_eq!(first.1, repeat.1);
        assert_eq!(store.session(&sid).unwrap()["input_revision"], 1);
        let stale = save(&store, &sid, body(0, "别的尺寸"), enabled()).unwrap_err();
        assert_eq!(stale.code, "revision_conflict");
        assert_eq!(list(&store, &sid, 0).unwrap().len(), 1);
        let goal = store.attempt(aid(&first.1)).unwrap();
        assert!(ProjectDialogue::read(goal["goal"].as_str().unwrap()).is_some());
        assert!(goal["base_preview_id"].is_null());
    }

    #[test]
    fn initial_ask_answer_is_bound_and_only_accepted_plan_can_build() {
        let (_data, store, sid) = setup();
        let first = save(&store, &sid, body(0, "给 M3 螺丝用"), enabled())
            .unwrap()
            .1;
        let id = aid(&first);
        assert!(
            store
                .source_build_job(
                    id,
                    BuildSource {
                        tool_call_id: None,
                        input_revision: 1,
                        files: Default::default()
                    }
                )
                .is_err()
        );
        store
            .accept_project_decision(
                id,
                ProjectDecisionInput {
                    input_revision: 1,
                    decision: ProjectAction::Ask {
                        need: ClarificationNeed::InitialProjectDimensions,
                    },
                },
            )
            .unwrap();
        assert!(store.previews(&sid).unwrap().is_empty());
        let answer = save(
            &store,
            &sid,
            body(1, "只穿过，中心开 4 毫米通孔"),
            enabled(),
        )
        .unwrap()
        .1;
        let id2 = aid(&answer);
        let observation = store.project_observation(id2).unwrap();
        assert_eq!(observation["clarification"]["attempt_id"], id);
        assert_eq!(observation["clarification"]["message_id"], first["id"]);
        assert_eq!(observation["clarification"]["text"], first["text"]);
        assert_eq!(
            store
                .accept_project_decision(id, create(1, "4"))
                .err()
                .unwrap()
                .code,
            "stale_attempt"
        );
        for invalid in ["4.201", "4e0", "1.99"] {
            assert!(
                store
                    .accept_project_decision(id2, create(2, invalid))
                    .is_err()
            );
            assert!(store.attempt(id2).unwrap()["checkpoint"].is_null());
        }
        let project = store
            .accept_project_decision(id2, create(2, "4.20"))
            .unwrap()
            .unwrap();
        assert!(store.accept_project_decision(id2, create(2, "8")).is_err());
        let files = project.files();
        for (path, text) in &files {
            store
                .append_event(
                    id2,
                    crate::contract::EventInput {
                        tool_timing: None,
                        input_revision: 2,
                        preview_id: None,
                        message: format!("Created {path}"),
                        stage: Some(crate::contract::ProgressStage::SourceTool),
                        clarification: None,
                        source_tool: Some(
                            crate::source_edit::SourceObservation::CreateSourceFile {
                                path: path.clone(),
                                sha256: hash(text.as_bytes()),
                                byte_length: text.len(),
                            },
                        ),
                    },
                )
                .unwrap();
        }
        assert!(
            store
                .append_event(
                    id2,
                    crate::contract::EventInput {
                        tool_timing: None,
                        input_revision: 2,
                        preview_id: None,
                        message: "Wrong file".into(),
                        stage: Some(crate::contract::ProgressStage::SourceTool),
                        clarification: None,
                        source_tool: Some(
                            crate::source_edit::SourceObservation::CreateSourceFile {
                                path: "extra.py".into(),
                                sha256: hash(b"extra"),
                                byte_length: 5,
                            }
                        ),
                    }
                )
                .is_err()
        );
        assert!(files["dimensions.py"].contains("40.5") && files["dimensions.py"].contains("4.2"));
        // The runner accepts all and only the files in the frozen project plan.
        let mut missing = files.clone();
        missing.remove("editable_parameters.py");
        assert!(
            store
                .source_build_job(
                    id2,
                    BuildSource {
                        tool_call_id: None,
                        input_revision: 2,
                        files: missing
                    }
                )
                .is_err()
        );
        let mut changed = files.clone();
        changed
            .get_mut("dimensions.py")
            .unwrap()
            .push_str("EXTRA = 1\n");
        assert!(
            store
                .source_build_job(
                    id2,
                    BuildSource {
                        tool_call_id: None,
                        input_revision: 2,
                        files: changed
                    }
                )
                .is_err()
        );
        let job = store
            .source_build_job(
                id2,
                BuildSource {
                    tool_call_id: None,
                    input_revision: 2,
                    files,
                },
            )
            .unwrap();
        let job = serde_json::to_value(job).unwrap();
        assert!(job.get("base_identity").is_none());
        assert_eq!(
            job["root_identity"]["model_uid"],
            store.session(&sid).unwrap()["model_uid"]
        );
        assert!(store.previews(&sid).unwrap().is_empty());
    }

    #[test]
    fn defaults_legacy_receipts_and_initial_no_action_do_not_change_source_contract() {
        let (_data, store, sid) = setup();
        let first = save(&store, &sid, body(0, "你好"), MessageAdmission::default())
            .unwrap()
            .1;
        assert_eq!(first["source_dispatch"]["status"], "disabled");
        let second = save(
            &store,
            &sid,
            {
                let mut chat = body(0, "你好");
                chat["source_context"]["base_preview_id"] = json!("a-selected-target");
                chat
            },
            MessageAdmission {
                source_enabled: true,
                ..Default::default()
            },
        )
        .unwrap()
        .1;
        assert_eq!(second["source_dispatch"]["status"], "no_action");
        assert_eq!(store.session(&sid).unwrap()["input_revision"], 0);
        let error = save(
            &store,
            &sid,
            body(0, "请把孔改一下"),
            MessageAdmission {
                source_enabled: true,
                ..Default::default()
            },
        )
        .unwrap_err();
        assert_eq!(error.code, "source_target_required");
        assert_eq!(list(&store, &sid, 0).unwrap().len(), 2);
        let mut input = body(0, "普通旧 HTTP 文本");
        input.as_object_mut().unwrap().remove("source_context");
        let old = save(&store, &sid, input.clone(), enabled()).unwrap().1;
        assert!(old.get("source_context").is_none() && old.get("source_dispatch").is_none());
        let id = message_source::dispatched_attempt(&store, &old)
            .unwrap()
            .unwrap();
        store
            .accept_project_decision(
                &id,
                ProjectDecisionInput {
                    input_revision: 1,
                    decision: ProjectAction::NoAction,
                },
            )
            .unwrap();
        assert_eq!(store.session(&sid).unwrap()["state"], "idle");
        assert_eq!(save(&store, &sid, input, enabled()).unwrap().1, old);
        assert_eq!(store.session(&sid).unwrap()["input_revision"], 1);
    }

    #[test]
    fn initial_never_takes_explicit_source_target_or_frozen_evidence() {
        let (_data, store, sid) = setup();
        let mut input = body(0, "通孔半径改为 1.9 mm");
        input["source_context"]["base_preview_id"] = json!("missing-preview");
        input["source_context"]["source_commit_id"] = json!("missing-commit");
        assert!(save(&store, &sid, input, enabled()).is_err());
        assert_eq!(store.session(&sid).unwrap()["input_revision"], 0);
        let input: MessageInput = serde_json::from_value(body(0, "做个方垫片")).unwrap();
        let prepared = PreparedMessage {
            received: None,
            #[cfg(feature = "pcb-inspect")]
            trial: None,
            sid: sid.clone(),
            digest: hash(&serde_json::to_vec(&input).unwrap()),
            input: Arc::new(input),
            attachments: vec![
                json!({"id":"evidence","preview_id":"old","source":{"kind":"annotation"}}),
            ],
        };
        let record = persist(&store, prepared, enabled()).unwrap().1;
        assert_eq!(record["source_dispatch"]["status"], "no_action");
        assert_eq!(record["attachments"][0]["preview_id"], "old");
        assert!(store.session(&sid).unwrap()["current_attempt_id"].is_null());
    }

    #[test]
    fn running_initial_correction_fences_old_revision_and_blocked_rolls_back() {
        let (_data, store, sid) = setup();
        let first = save(&store, &sid, body(0, "first"), enabled()).unwrap().1;
        let blocked = MessageAdmission {
            blocked: true,
            ..enabled()
        };
        assert_eq!(
            save(&store, &sid, body(1, "blocked"), blocked)
                .unwrap_err()
                .code,
            "agent_busy"
        );
        assert_eq!(list(&store, &sid, 0).unwrap().len(), 1);
        let second = save(&store, &sid, body(1, "corrected"), enabled())
            .unwrap()
            .1;
        assert_eq!(store.attempt(aid(&first)).unwrap()["state"], "superseded");
        assert_eq!(
            store
                .accept_project_decision(aid(&first), create(1, "4"))
                .err()
                .unwrap()
                .code,
            "stale_attempt"
        );
        store
            .finish(
                aid(&second),
                FinishAttempt {
                    input_revision: 2,
                    outcome: Outcome::Failed,
                },
            )
            .unwrap();
        assert_eq!(
            save(&store, &sid, first_to_input(&first), enabled())
                .unwrap()
                .1,
            first
        );
        assert_eq!(store.session(&sid).unwrap()["input_revision"], 2);
    }
    #[test]
    fn archived_session_and_other_workflow_never_become_initial_dialogues() {
        let (_data, store, sid) = setup();
        let old = store
            .start_attempt(
                &sid,
                crate::contract::StartAttempt {
                    expected_input_revision: 0,
                    base_preview_id: None,
                    goal: "public import".into(),
                },
            )
            .unwrap();
        let id = old["id"].as_str().unwrap();
        let record = save(&store, &sid, body(1, "做个方垫片"), enabled())
            .unwrap()
            .1;
        assert_eq!(record["source_dispatch"]["status"], "no_action");
        assert_eq!(store.session(&sid).unwrap()["current_attempt_id"], id);
        store
            .finish(
                id,
                FinishAttempt {
                    input_revision: 1,
                    outcome: Outcome::Completed,
                },
            )
            .unwrap();
        // A minimal historical row is sufficient to exercise routing, with no
        // geometry import or CAD execution required by this storage test.
        store.connection().unwrap().execute("INSERT INTO previews(id,session_id,attempt_id,input_revision,source_python,parameters,geometry_refs,stl,sha256) VALUES ('old-preview',?1,?2,1,'','{}','[]',x'00','test')",params![sid,id]).unwrap();
        let record = save(&store, &sid, body(1, "做个方垫片"), enabled())
            .unwrap()
            .1;
        assert_eq!(record["source_dispatch"]["status"], "no_action");
        assert_eq!(store.session(&sid).unwrap()["input_revision"], 1);
        assert_eq!(store.previews(&sid).unwrap().len(), 1);
    }

    #[test]
    fn raw_initial_goals_cannot_bypass_message_opt_in() {
        let (_data, store, sid) = setup();
        for goal in [
            json!({"command":"create_cad_source_project","side_mm":40,"hole_diameter_mm":4,"thickness_mm":4}),
            json!({"command":"create_cad_source_project","extra":"malformed"}),
            json!({"command":"plan_initial_source_project","message_id":1,"clarification_of":null}),
        ] {
            assert!(
                store
                    .start_attempt(
                        &sid,
                        crate::contract::StartAttempt {
                            expected_input_revision: 0,
                            base_preview_id: None,
                            goal: goal.to_string()
                        }
                    )
                    .is_err()
            );
        }
        assert_eq!(store.session(&sid).unwrap()["input_revision"], 0);
        let accepted = save(&store, &sid, body(0, "做个方垫片"), enabled())
            .unwrap()
            .1;
        assert!(
            store
                .accept_project_decision(aid(&accepted), create(1, "4"))
                .unwrap()
                .is_some()
        );
    }

    fn first_to_input(record: &Value) -> Value {
        json!({"submission_id":record["submission_id"],"text":record["text"],"attachments":[],"source_context":record["source_context"]})
    }
}
