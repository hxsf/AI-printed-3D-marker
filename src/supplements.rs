use crate::{
    cad_review::CadWorker,
    contract::{
        CadReviewInput, SCRIPTED_SECTION_NORMAL, SCRIPTED_SECTION_ORIGIN, SCRIPTED_SECTION_TITLE,
        ScriptedCheckpoint,
    },
    snapshot::hash,
    store::{Error, Result, Store, event, fence, finish_attempt, parse, text},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use image::{ImageFormat, ImageReader, Limits};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{io::Cursor, sync::Arc};
use uuid::Uuid;

pub(crate) const REQUEST_LIMIT: usize = 3 * 1024 * 1024;
const IMAGE_LIMIT: usize = 2 * 1024 * 1024;
const SECTION_LIMIT: usize = 4 * 1024 * 1024;

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SupplementInput {
    input_revision: i64,
    submission_id: String,
    material: Material,
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
enum Material {
    Text {
        text: String,
    },
    Image {
        alt: String,
        data_base64: String,
    },
    Section {
        title: String,
        origin_mm: [f64; 3],
        normal: [f64; 3],
    },
}

pub(crate) struct Asset {
    pub(crate) bytes: Vec<u8>,
    pub(crate) content_type: &'static str,
    pub(crate) digest: String,
}

impl Asset {
    fn new(bytes: Vec<u8>, content_type: &'static str) -> Self {
        let digest = hash(&bytes);
        Self {
            bytes,
            content_type,
            digest,
        }
    }

    fn descriptor(&self, preview: &str, id: &str) -> Value {
        json!({"url":format!("/v1/previews/{preview}/supplements/{id}/asset"),
               "media_type":self.content_type,"sha256":self.digest,"byte_length":self.bytes.len()})
    }
}

pub(crate) fn raster(encoded: &str) -> Result<Asset> {
    if encoded.len() > IMAGE_LIMIT.div_ceil(3) * 4 {
        return Err(Error::invalid("Image must be at most 2 MiB"));
    }
    let bytes = STANDARD
        .decode(encoded)
        .map_err(|_| Error::invalid("Invalid image base64"))?;
    if bytes.len() > IMAGE_LIMIT {
        return Err(Error::invalid("Image must be at most 2 MiB"));
    }
    let format = image::guess_format(&bytes)
        .ok()
        .filter(|format| matches!(format, ImageFormat::Png | ImageFormat::Jpeg))
        .ok_or_else(|| Error::invalid("Expected a PNG or JPEG image"))?;
    let mut reader = ImageReader::with_format(Cursor::new(bytes), format);
    let mut limits = Limits::default();
    limits.max_image_width = Some(2048);
    limits.max_image_height = Some(2048);
    limits.max_alloc = Some(32 * 1024 * 1024);
    reader.limits(limits);
    let static_pixels = reader
        .decode()
        .map_err(|_| Error::invalid("Image cannot be decoded within the 2048 px limits"))?;
    // Archive a fresh raster; input metadata and trailing bytes never reach the browser.
    let mut output = Cursor::new(Vec::new());
    static_pixels
        .write_to(&mut output, ImageFormat::Png)
        .map_err(|error| Error::internal(error.to_string()))?;
    let bytes = output.into_inner();
    if bytes.len() > IMAGE_LIMIT {
        return Err(Error::invalid("Normalized PNG exceeds 2 MiB"));
    }
    Ok(Asset::new(bytes, "image/png"))
}

fn owner(
    conn: &Connection,
    attempt: &str,
    preview: &str,
    input: &SupplementInput,
) -> Result<(String, bool)> {
    let attempt_record = fence(conn, attempt, input.input_revision, false)?;
    let session = attempt_record["session_id"].as_str().unwrap().to_owned();
    if let Some(archived) = ScriptedCheckpoint::archived_preview(&attempt_record) {
        let promised = matches!(&input.material, Material::Section { title, origin_mm, normal }
            if title == SCRIPTED_SECTION_TITLE && *origin_mm == SCRIPTED_SECTION_ORIGIN
                && *normal == SCRIPTED_SECTION_NORMAL);
        if archived != preview || input.submission_id != preview || !promised {
            return Err(Error::reference(
                "Scripted delivery requires the promised section of the checkpointed preview",
            ));
        }
        return Ok((session, true));
    }
    let eligible = conn
        .query_row(
            "SELECT 1 FROM previews p JOIN preview_snapshots s ON s.preview_id=p.id
         WHERE p.id=?1 AND p.attempt_id=?2 AND p.input_revision=?3",
            params![preview, attempt, input.input_revision],
            |_| Ok(()),
        )
        .optional()?
        .is_some();
    if !eligible {
        return Err(Error::reference(
            "Supplement requires an archived preview from this attempt",
        ));
    }
    Ok((session, false))
}

fn existing(
    conn: &Connection,
    attempt: &str,
    submission: &str,
    digest: &str,
) -> Result<Option<Value>> {
    let row = conn
        .query_row(
            "SELECT e.id,e.session_id,e.preview_id,e.payload,s.request_sha256
         FROM preview_supplements s JOIN events e ON e.id=s.event_id
         WHERE e.attempt_id=?1 AND s.id=?2",
            params![attempt, submission],
            |row| {
                Ok((
                    row.get::<_, i64>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    parse(row.get(3)?)?,
                    row.get::<_, String>(4)?,
                ))
            },
        )
        .optional()?;
    match row {
        Some((id, session, preview, payload, hash)) if hash == digest => Ok(Some(
            json!({"id":id,"session_id":session,"attempt_id":attempt,"preview_id":preview,
                           "kind":"supplement","payload":payload}),
        )),
        Some(_) => Err(Error::new(
            409,
            "supplement_conflict",
            "Submission ID already has different content or preview",
        )),
        None => Ok(None),
    }
}

async fn blocking<T, F>(read: F) -> Result<T>
where
    T: Send + 'static,
    F: FnOnce() -> Result<T> + Send + 'static,
{
    tokio::task::spawn_blocking(read)
        .await
        .map_err(|error| Error::internal(error.to_string()))?
}

pub(crate) async fn append(
    store: Arc<Store>,
    worker: Option<Arc<CadWorker>>,
    attempt: String,
    preview: String,
    mut input: SupplementInput,
) -> Result<(bool, Value)> {
    let id = Uuid::parse_str(&input.submission_id)
        .map_err(|_| Error::invalid("submission_id must be a UUID"))?
        .to_string();
    input.submission_id.clone_from(&id);
    let digest = hash(&serde_json::to_vec(&(&preview, &input))?);
    let (input, prior) = {
        let (store, attempt, preview, id, digest) = (
            store.clone(),
            attempt.clone(),
            preview.clone(),
            id.clone(),
            digest.clone(),
        );
        blocking(move || {
            let conn = store.connection()?;
            owner(&conn, &attempt, &preview, &input)?;
            let prior = existing(&conn, &attempt, &id, &digest)?;
            Ok((input, prior))
        })
        .await?
    };
    if let Some(value) = prior {
        return Ok((false, value));
    }

    let (payload, asset) = match &input.material {
        Material::Text { text: message } => {
            text(message, "text", 32_768)?;
            (
                json!({"material":{"kind":"text","id":id,"text":message}}),
                None,
            )
        }
        Material::Image { alt, data_base64 } => {
            text(alt, "alt", 256)?;
            let encoded = data_base64.clone();
            let asset = blocking(move || raster(&encoded)).await?;
            (
                json!({"material":{"kind":"image","id":id,"alt":alt,"asset":asset.descriptor(&preview,&id)}}),
                Some(asset),
            )
        }
        Material::Section {
            title,
            origin_mm,
            normal,
        } => {
            text(title, "title", 256)?;
            let worker = worker.ok_or_else(|| {
                Error::new(503, "cad_unavailable", "CAD worker is not configured")
            })?;
            let mut response = worker
                .query(
                    store.clone(),
                    preview.clone(),
                    CadReviewInput::Section {
                        section_id: id.clone(),
                        revision: 0,
                        origin_mm: *origin_mm,
                        normal: *normal,
                    },
                )
                .await?;
            if let Some(brep) = response["result"]["brep"].as_object_mut() {
                brep.remove("data_base64");
            }
            let plane = response["result"]["plane"].clone();
            let bytes = serde_json::to_vec(&response)?;
            if bytes.len() > SECTION_LIMIT {
                return Err(Error::invalid("Section drawing exceeds 4 MiB"));
            }
            let asset = Asset::new(bytes, "application/json");
            (
                json!({"material":{"kind":"section","id":id,"title":title,"plane":plane,
                               "asset":asset.descriptor(&preview,&id)}}),
                Some(asset),
            )
        }
    };

    blocking(move || {
        let mut conn = store.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        // A CAD worker or image decode can finish after a newer attempt starts.
        let (session, completes_replay) = owner(&tx, &attempt, &preview, &input)?;
        if let Some(value) = existing(&tx, &attempt, &id, &digest)? {
            return Ok((false, value));
        }
        let value = event(&tx, &session, &attempt, Some(&preview), "supplement", payload)?;
        tx.execute(
            "INSERT INTO preview_supplements(preview_id,id,event_id,request_sha256,content,sha256,media_type)
             VALUES (?1,?2,?3,?4,?5,?6,?7)",
            params![preview,id,value["id"].as_i64(),digest,asset.as_ref().map(|asset| &asset.bytes),
                    asset.as_ref().map(|asset| &asset.digest),asset.as_ref().map(|asset| asset.content_type)],
        )?;
        if completes_replay {
            finish_attempt(&tx, &attempt, &session, "completed")?;
        }
        tx.commit()?;
        Ok((true, value))
    }).await
}

pub(crate) fn asset(store: &Store, preview: &str, id: &str) -> Result<(Vec<u8>, String, String)> {
    let data: (Vec<u8>, String, String) = store
        .connection()?
        .query_row(
            "SELECT content,sha256,media_type FROM preview_supplements
         WHERE preview_id=?1 AND id=?2 AND content IS NOT NULL",
            params![preview, id],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?
        .ok_or_else(Error::missing)?;
    if hash(&data.0) != data.1 {
        return Err(Error::internal(
            "Preview supplement asset failed its digest check",
        ));
    }
    Ok(data)
}
