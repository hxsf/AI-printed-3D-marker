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
use rusqlite::{Connection, OptionalExtension, Row, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{collections::HashSet, sync::Arc};
use uuid::Uuid;

const PAGE_SIZE: usize = 20;
const MAX_ATTACHMENTS: usize = 16;
pub(crate) const MAX_TEXT_BYTES: usize = 32 * 1024;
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
    #[serde(default, skip_serializing_if = "Option::is_none")]
    mesh_hit: Option<MeshHit>,
}

#[derive(Clone, Copy, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct MeshHit {
    triangle: u32,
    weights: Point,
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
    message_files::decorate(conn, record)
}

fn submission_conflict() -> Error {
    Error::new(
        409,
        "submission_conflict",
        "Submission ID already belongs to different content",
    )
}

fn read_submission(
    conn: &Connection,
    sid: &str,
    submission: &str,
) -> Result<Option<(Value, String)>> {
    Ok(conn
        .query_row(
            "SELECT id,submission_id,text,attachments,request_sha256 FROM conversation_messages
         WHERE session_id=?1 AND submission_id=?2",
            params![sid, submission],
            |row| Ok((message(row, sid)?, row.get::<_, String>(4)?)),
        )
        .optional()?)
}

fn existing(conn: &Connection, sid: &str, submission: &str, digest: &str) -> Result<Option<Value>> {
    match read_submission(conn, sid, submission)? {
        Some((_, stored)) if stored != digest => Err(submission_conflict()),
        Some((record, _)) => Ok(Some(decorate(conn, record)?)),
        None => Ok(None),
    }
}

// None means no committed receipt at read time. A racing POST may still commit.
pub(crate) fn receipt(store: &Store, sid: &str, submission: &str) -> Result<Option<Value>> {
    if Uuid::parse_str(submission).is_err() {
        return Err(Error::invalid("Invalid submission ID"));
    }
    let conn = store.connection()?;
    session_exists(&conn, sid)?;
    read_submission(&conn, sid, submission)?
        .map(|(record, _)| decorate(&conn, record))
        .transpose()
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
        || input.text.len() > MAX_TEXT_BYTES
        || input.files.len() > 1
        || input.attachments.len() + input.files.len() > MAX_ATTACHMENTS
        || (input.text.trim().is_empty() && input.attachments.is_empty() && input.files.is_empty())
    {
        return Err(Error::invalid(
            "Supply a submission UUID, up to 32 KiB of text, and up to 16 attachments including at most one file",
        ));
    }
    if input.source_context.as_ref().is_some_and(|c| {
        c.approved_scope.is_some()
            && (c.clarification_of.is_none()
                || c.base_preview_id.is_none()
                || c.source_commit_id.is_none()
                || c.correction_of.is_some())
    }) {
        return Err(Error::invalid("只能在原版追问下明确补答并确认工件范围。"));
    }
    if input.file_action.is_some() {
        if input.files.len() != 1
            || !input.attachments.is_empty()
            || input.source_context.as_ref().is_none_or(|c| {
                c.base_preview_id.is_some()
                    || c.source_commit_id.is_some()
                    || c.clarification_of.is_some()
                    || c.correction_of.is_some()
                    || c.expected_input_revision < 0
            })
        {
            return Err(Error::invalid(
                "请在尚无模型的会话单独导入文件，不能同时指定父版、选区或补答。",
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

// cad_samples.mesh emits exactly the same triangles to GLB and STL. Resolve
// the local index against the frozen face and read only that one STL record.
// This recovers a display hint in CAD axes, never a BREP projection.
fn display_hit(
    store: &Store,
    pid: &str,
    reference: &Value,
    hit: MeshHit,
    point: Option<Point>,
) -> Result<Value> {
    let invalid = || Error::reference("Display hit does not match the selected preview face");
    let point = point.ok_or_else(invalid)?;
    if reference["kind"] != "face"
        || !hit.weights.iter().all(|w| (-1e-7..=1.0000001).contains(w))
        || (hit.weights.iter().sum::<f64>() - 1.).abs() > 1e-7
    {
        return Err(invalid());
    }
    let resolved = store.resolve_reference(pid, serde_json::from_value(reference.clone())?)?;
    let row = &resolved["locator"];
    let local = u64::from(hit.triangle);
    if local >= row["triangle_count"].as_u64().ok_or_else(invalid)? {
        return Err(invalid());
    }
    let start = row["stl_triangle_start"].as_u64().ok_or_else(invalid)?;
    let offset = start
        .checked_add(local)
        .and_then(|n| n.checked_mul(50))
        .and_then(|n| n.checked_add(85)) // SQLite substr is one-based, STL header is 84 bytes.
        .ok_or_else(invalid)?;
    let data: Vec<u8> = store.connection()?.query_row(
        "SELECT substr(stl, ?2, 48) FROM previews WHERE id=?1",
        params![pid, offset],
        |r| r.get(0),
    )?;
    if data.len() != 48 {
        return Err(invalid());
    }
    let mut values = [0.; 12];
    for (v, bytes) in values.iter_mut().zip(data.chunks_exact(4)) {
        *v = f32::from_le_bytes(bytes.try_into().map_err(|_| invalid())?) as f64;
        if !v.is_finite() {
            return Err(invalid());
        }
    }
    let normal = [values[0], values[1], values[2]];
    if (dot(normal, normal) - 1.).abs() > 1e-5 {
        return Err(invalid());
    }
    let weights = hit.weights.map(|w| w.max(0.));
    let sum = weights.iter().sum::<f64>();
    let mut mm = [0.; 3];
    for i in 0..3 {
        let vertices = [values[3 + i], values[6 + i], values[9 + i]];
        mm[i] = dot(weights, vertices) / sum;
        // Allow float32 rounding between GLB metres and STL millimetres.
        let scale = vertices.map(f64::abs).into_iter().fold(1., f64::max);
        if (mm[i] - point[i]).abs() > 0.001 + 3e-7 * scale {
            return Err(invalid());
        }
    }
    Ok(json!({"point_mm":mm, "normal_xyz":normal}))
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
            let (pid, id, hit, point) = (
                pid.clone(),
                annotation_id.clone(),
                view.mesh_hit,
                view.point,
            );
            let (stored, display) = run(store, move |store| {
                let stored = annotation(store, &pid, &id)?;
                let display = hit
                    .map(|h| display_hit(store, &pid, &stored["reference"], h, point))
                    .transpose()?;
                Ok((stored, display))
            })
            .await?;
            let mut source = json!({"kind":"annotation", "annotation":stored, "view":view});
            if let Some(display) = display {
                source["display_hit"] = display;
            }
            source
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

pub(crate) async fn send(
    store: Arc<Store>,
    cad: Option<Arc<CadWorker>>,
    sid: String,
    input: MessageInput,
    supervisor: Option<Arc<AgentSupervisor>>,
    selected: Option<crate::provider::Selection>,
) -> Result<(bool, Value)> {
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
        return Ok((false, record));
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
    };
    if let Some(supervisor) = supervisor {
        supervisor.accept_message(prepared, selected).await
    } else {
        run(store, move |store| {
            persist(store, prepared, MessageAdmission::default(), None)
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
}

#[derive(Default, Clone, Copy)]
pub(crate) struct MessageAdmission {
    pub busy: bool,
    pub blocked: bool,
}

pub(crate) fn persist(
    store: &Store,
    prepared: PreparedMessage,
    admission: MessageAdmission,
    mut model: Option<&mut crate::provider::Selection>,
) -> Result<(bool, Value)> {
    let online = model.is_some();
    let PreparedMessage {
        sid,
        input,
        digest,
        mut attachments,
        received,
    } = prepared;
    let submission = &input.submission_id;
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    if let Some(record) = existing(&tx, &sid, submission, &digest)? {
        return Ok((false, record));
    }
    if let Some(context) = &input.source_context
        && let Some(candidate) = &context.correction_of
    {
        if !online
            || !input.files.is_empty()
            || context.clarification_of.is_some()
            || input.text.trim().is_empty()
        {
            return Err(Error::invalid("请在受管会话中单独发送纠偏要求。"));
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
    if let Some(context) = input.source_context.as_ref()
        && let Some(question) = context.clarification_of.as_deref()
    {
        // Replay above never needs a second grant. Only fresh answers can
        // claim the active question, under this same write transaction.
        crate::provider::Selection::bind_question(
            &tx,
            model.as_deref_mut(),
            &sid,
            question,
            context.expected_input_revision,
        )?;
        let added = message_source::bind_answer(&tx, &sid, question, context, &mut attachments)?;
        if input.text.trim().is_empty() && added == 0 {
            return Err(Error::invalid("请补充文字或勾选新标注。"));
        }
    }
    let frozen = serde_json::to_string(&attachments)?;
    ensure_previews(&tx, &sid, &input)?;
    tx.execute(
        "INSERT INTO conversation_messages(session_id,submission_id,request_sha256,text,attachments)
         VALUES (?1,?2,?3,?4,?5)",
        params![sid, submission, digest, input.text, frozen],
    )?;
    let record = json!({"id":tx.last_insert_rowid(), "session_id":sid,
        "submission_id":submission, "role":"user", "text":input.text, "attachments":attachments});
    if input.source_context.is_some() {
        let requested = match input.file_action {
            Some(FileAction::BuildFreecad) => input.files.first(),
            _ => None,
        };
        crate::projects::prepare_copy(store, &tx, &sid, requested)?;
    }
    if let Some(file) = input.files.first() {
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
        if let Some(selection) = model {
            message_source::accept(store, &tx, &sid, &record, context, admission, selection)?;
        } else {
            message_source::save_dispatch(
                &tx,
                &record,
                context,
                &json!({"status":"disabled"}),
                None,
            )?;
        }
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

#[cfg(test)]
pub(crate) fn prepared_for_test(
    sid: &str,
    payload: Value,
    attachments: Vec<Value>,
) -> PreparedMessage {
    let input: MessageInput = serde_json::from_value(payload).unwrap();
    PreparedMessage {
        sid: sid.into(),
        digest: hash(&serde_json::to_vec(&input).unwrap()),
        input: Arc::new(input),
        attachments,
        received: None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn unconfigured_chat_only_saves_messages() {
        let data = tempfile::tempdir().unwrap();
        let store = Arc::new(Store::open(data.path().into()).unwrap());
        let session = store.create_session().unwrap();
        let sid = session["id"].as_str().unwrap();
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!(
            "http://{}/v1/sessions/{sid}/messages",
            listener.local_addr().unwrap()
        );
        let app = crate::api::router_with_remote_worker(store.clone(), None, None);
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let http = reqwest::Client::builder().no_proxy().build().unwrap();
        let mut request = json!({
            "submission_id": Uuid::new_v4().to_string(), "text":"做一块方垫片，边长 40 mm，厚 4 mm，孔径 8 mm",
            "attachments": [], "source_context": {
                "base_preview_id": null, "source_commit_id": null, "expected_input_revision": 0
            }
        });
        let response = http.post(&url).json(&request).send().await.unwrap();
        assert_eq!(response.status(), 201);
        let saved = response.json::<Value>().await.unwrap();
        assert_eq!(saved["text"], request["text"]);
        assert_eq!(saved["source_dispatch"], json!({"status":"disabled"}));
        request["submission_id"] = json!(Uuid::new_v4().to_string());
        request["local_initial"] = json!("square-washer-v1");
        let rejected = http.post(&url).json(&request).send().await.unwrap();
        assert!(rejected.status().is_client_error());
        assert_eq!(list(&store, sid, 0).unwrap().len(), 1);
        assert_eq!(store.session(sid).unwrap(), session);
        server.abort();
    }
}
