//! Explicit user images attached to an immutable capture, never capture-time evidence.
use crate::{
    feedback_budget,
    feedback_content::clean_text,
    feedback_discard,
    snapshot::hash,
    store::{Error, Result, Store, text},
    supplements,
};
use image::{ImageFormat, ImageReader};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{collections::HashSet, io::Cursor};
use uuid::Uuid;

pub(crate) const REQUEST_LIMIT: usize = supplements::REQUEST_LIMIT;
const MAX_IMAGES: usize = 4;
const MAX_TOTAL_BYTES: usize = 6 * 1024 * 1024;
const MAX_IMAGE_BYTES: usize = 2 * 1024 * 1024;
type File = (String, Vec<u8>, String);

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct UploadInput {
    submission_id: String,
    alt: String,
    data_base64: String,
}

fn normalized_id(value: &str) -> Result<String> {
    Uuid::parse_str(value)
        .map(|id| id.to_string())
        .map_err(|_| Error::invalid("Expected a UUID identifier"))
}

fn mismatch() -> Error {
    Error::new(
        409,
        "feedback_image_mismatch",
        "Saved feedback image failed its integrity check",
    )
}

fn capture_scope(conn: &Connection, sid: &str, capture: &str) -> Result<()> {
    feedback_discard::ensure_active(conn, sid, capture)?;
    let (raw, sha): (String, String) = conn
        .query_row(
            "SELECT manifest,manifest_sha256 FROM feedback_captures WHERE id=?1 AND session_id=?2",
            params![capture, sid],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?
        .ok_or_else(Error::missing)?;
    let value: Value = serde_json::from_str(&raw).map_err(|_| mismatch())?;
    if hash(raw.as_bytes()) != sha || value["id"] != capture || value["scope"]["session_id"] != sid
    {
        return Err(mismatch());
    }
    Ok(())
}

fn dimensions(bytes: &[u8]) -> Result<(u32, u32)> {
    if bytes.len() > MAX_IMAGE_BYTES || !bytes.starts_with(b"\x89PNG\r\n\x1a\n") {
        return Err(mismatch());
    }
    // Pixels were decoded and normalized by supplements::raster. Read only the
    // normalized PNG header here; do not perform a second raster decode.
    let size = ImageReader::with_format(Cursor::new(bytes), ImageFormat::Png)
        .into_dimensions()
        .map_err(|_| mismatch())?;
    if size.0 == 0 || size.1 == 0 || size.0 > 2048 || size.1 > 2048 {
        return Err(mismatch());
    }
    Ok(size)
}

struct SavedImage {
    id: String,
    alt: String,
    bytes: Vec<u8>,
    sha256: String,
    width: u32,
    height: u32,
}

fn saved_image(conn: &Connection, capture: &str, image: &str) -> Result<SavedImage> {
    let (alt,bytes,digest,media,width,height): (String,Vec<u8>,String,String,u32,u32) = conn.query_row(
        "SELECT alt,content,sha256,media_type,width,height FROM feedback_images WHERE capture_id=?1 AND id=?2",
        params![capture,image],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?,r.get(3)?,r.get(4)?,r.get(5)?)),
    ).optional()?.ok_or_else(Error::missing)?;
    if media != "image/png" || hash(&bytes) != digest || dimensions(&bytes)? != (width, height) {
        return Err(mismatch());
    }
    Ok(SavedImage {
        id: image.into(),
        alt,
        bytes,
        sha256: digest,
        width,
        height,
    })
}

fn metadata(image: &SavedImage, capture: &str) -> Value {
    let (alt, filtering) = clean_text(&image.alt, 256);
    json!({"kind":"user_uploaded_image","capture_id":capture,"image_id":image.id,"alt":alt,
        "media_type":"image/png","width":image.width,"height":image.height,
        "sha256":image.sha256,"byte_length":image.bytes.len(),"filtering":filtering,
        "origin":"explicit_user_upload_after_capture","no_ocr":true})
}

fn receipt(conn: &Connection, sid: &str, capture: &str, image: &str) -> Result<Value> {
    let image = saved_image(conn, capture, image)?;
    let mut value = metadata(&image, capture);
    value["id"] = json!(image.id);
    value["session_id"] = json!(sid);
    value["download_url"] = json!(format!(
        "/v1/sessions/{sid}/feedback-captures/{capture}/images/{}/asset",
        image.id
    ));
    Ok(value)
}

fn prior(
    conn: &Connection,
    sid: &str,
    capture: &str,
    submission: &str,
    request_hash: &str,
) -> Result<Option<Value>> {
    let previous: Option<(String,String)> = conn.query_row(
        "SELECT id,request_sha256 FROM feedback_images WHERE capture_id=?1 AND submission_id=?2",
        params![capture,submission],|r|Ok((r.get(0)?,r.get(1)?)),
    ).optional()?;
    match previous {
        Some((id, digest)) if digest == request_hash => Ok(Some(receipt(conn, sid, capture, &id)?)),
        Some(_) => Err(Error::new(
            409,
            "feedback_image_conflict",
            "Submission ID already stores a different image or caption",
        )),
        None => Ok(None),
    }
}

fn budget(conn: &Connection, capture: &str, new_bytes: usize) -> Result<()> {
    let (count, total): (usize, usize) = conn.query_row(
        "SELECT count(*),coalesce(sum(length(content)),0) FROM feedback_images WHERE capture_id=?1",
        [capture],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    if count >= MAX_IMAGES
        || total
            .checked_add(new_bytes)
            .is_none_or(|total| total > MAX_TOTAL_BYTES)
    {
        return Err(Error::invalid(
            "A capture accepts at most four images and 6 MiB of normalized image bytes",
        ));
    }
    Ok(())
}

pub(crate) fn upload(
    store: &Store,
    sid: &str,
    capture: &str,
    mut input: UploadInput,
) -> Result<(bool, Value)> {
    let sid = normalized_id(sid)?;
    let capture = normalized_id(capture)?;
    input.submission_id = normalized_id(&input.submission_id)?;
    text(&input.alt, "alt", 256)?;
    if input.data_base64.len() > MAX_IMAGE_BYTES.div_ceil(3) * 4 {
        return Err(Error::invalid("Image must be at most 2 MiB"));
    }
    let request_hash = hash(&serde_json::to_vec(
        &json!({"capture_id":capture,"input":input}),
    )?);
    {
        let conn = store.connection()?;
        capture_scope(&conn, &sid, &capture)?;
        if let Some(previous) = prior(&conn, &sid, &capture, &input.submission_id, &request_hash)? {
            return Ok((false, previous));
        }
        feedback_budget::reserve(&conn, 1)?;
        budget(&conn, &capture, 0)?;
    }
    // The API calls this function on its blocking pool. Decode outside the
    // Store lock, then recheck ownership, idempotence and quotas transactionally.
    let normalized = supplements::raster(&input.data_base64)?;
    let (width, height) = dimensions(&normalized.bytes)?;
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    capture_scope(&tx, &sid, &capture)?;
    if let Some(previous) = prior(&tx, &sid, &capture, &input.submission_id, &request_hash)? {
        return Ok((false, previous));
    }
    budget(&tx, &capture, normalized.bytes.len())?;
    let id = Uuid::new_v4().to_string();
    feedback_budget::reserve(
        &tx,
        feedback_budget::row_bytes(
            &[
                &id,
                &capture,
                &input.submission_id,
                &request_hash,
                &input.alt,
                &normalized.digest,
                normalized.content_type,
            ],
            &[&normalized.bytes],
            2,
        )?,
    )?;
    tx.execute("INSERT INTO feedback_images(id,capture_id,submission_id,request_sha256,alt,content,sha256,media_type,width,height) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10)",
        params![id,capture,input.submission_id,request_hash,input.alt,normalized.bytes,normalized.digest,normalized.content_type,width,height])?;
    let result = receipt(&tx, &sid, &capture, &id)?;
    tx.commit()?;
    Ok((true, result))
}

pub(crate) fn asset(
    store: &Store,
    sid: &str,
    capture: &str,
    image: &str,
) -> Result<(Vec<u8>, String, String)> {
    let sid = normalized_id(sid)?;
    let capture = normalized_id(capture)?;
    let image = normalized_id(image)?;
    let conn = store.connection()?;
    capture_scope(&conn, &sid, &capture)?;
    let saved = saved_image(&conn, &capture, &image)?;
    Ok((saved.bytes, saved.sha256, "image/png".into()))
}

/// Select only IDs explicitly named by the caller; uploads are not constrained
/// by API-event cutoffs and are labelled separately from capture-time evidence.
pub(crate) fn selected(
    conn: &Connection,
    sid: &str,
    capture: &str,
    image_ids: &[String],
    start_index: usize,
) -> Result<(Vec<File>, Value)> {
    let sid = normalized_id(sid)?;
    let capture = normalized_id(capture)?;
    capture_scope(conn, &sid, &capture)?;
    if image_ids.len() > MAX_IMAGES
        || start_index == 0
        || start_index
            .checked_add(image_ids.len().saturating_sub(1))
            .is_none_or(|last| last > 9999)
    {
        return Err(Error::invalid(
            "Select at most four images with valid generated file indices",
        ));
    }
    let mut files = Vec::new();
    let mut images = Vec::new();
    let mut seen = HashSet::new();
    let (mut redactions, mut truncations, mut total) = (0, 0, 0usize);
    for (offset, id) in image_ids.iter().enumerate() {
        let id = normalized_id(id)?;
        if !seen.insert(id.clone()) {
            return Err(Error::invalid("Selected image IDs must be unique"));
        }
        let saved = saved_image(conn, &capture, &id).map_err(|error| {
            if error.status == 404 {
                Error::reference("Selected image must belong to this capture")
            } else {
                error
            }
        })?;
        total = total
            .checked_add(saved.bytes.len())
            .filter(|n| *n <= MAX_TOTAL_BYTES)
            .ok_or_else(|| Error::invalid("Selected images exceed 6 MiB"))?;
        let index = start_index + offset;
        let mut value = metadata(&saved, &capture);
        value["image_file"] = json!(format!("evidence/{index:04}.png"));
        redactions += value["filtering"]["redactions"].as_u64().unwrap_or(0);
        truncations += value["filtering"]["truncations"].as_u64().unwrap_or(0);
        files.push((
            format!("evidence/{index:04}.json"),
            serde_json::to_vec(&value)?,
            "application/json".into(),
        ));
        files.push((
            format!("evidence/{index:04}.png"),
            saved.bytes,
            "image/png".into(),
        ));
        images.push(value);
    }
    Ok((
        files,
        json!({"selected_image_count":images.len(),"images":images,"redactions":redactions,"truncations":truncations,
        "normalized_image_bytes":total,"no_ocr":true,"origin":"explicit_user_upload_after_capture"}),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use base64::{Engine, engine::general_purpose::STANDARD};

    fn setup() -> (tempfile::TempDir, Store, String, String) {
        let dir = tempfile::tempdir().unwrap();
        let store = Store::open(dir.path().to_owned()).unwrap();
        let sid = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        let capture = Uuid::new_v4().to_string();
        add_capture(&store, &sid, &capture);
        (dir, store, sid, capture)
    }

    fn add_capture(store: &Store, sid: &str, capture: &str) {
        let manifest =
            json!({"id":capture,"scope":{"session_id":sid},"synthetic_test_only":true}).to_string();
        store.connection().unwrap().execute("INSERT INTO feedback_captures(id,session_id,submission_id,request_sha256,manifest,manifest_sha256) VALUES (?1,?2,?1,'synthetic',?3,?4)",params![capture,sid,manifest,hash(manifest.as_bytes())]).unwrap();
    }

    fn encoded_image(format: ImageFormat, width: u32) -> String {
        let mut output = Cursor::new(Vec::new());
        image::DynamicImage::new_rgb8(width, 2)
            .write_to(&mut output, format)
            .unwrap();
        output
            .get_mut()
            .extend_from_slice(b"SYNTHETIC INPUT TRAILING SECRET");
        STANDARD.encode(output.into_inner())
    }

    fn input(id: &str, encoded: &str, alt: &str) -> UploadInput {
        UploadInput {
            submission_id: id.into(),
            alt: alt.into(),
            data_base64: encoded.into(),
        }
    }

    #[test]
    fn png_jpeg_are_normalized_bound_and_idempotent_without_capture_mutation() {
        let (_dir, store, sid, capture) = setup();
        let before: String = store
            .connection()
            .unwrap()
            .query_row(
                "SELECT manifest FROM feedback_captures WHERE id=?1",
                [&capture],
                |r| r.get(0),
            )
            .unwrap();
        for format in [ImageFormat::Png, ImageFormat::Jpeg] {
            let id = Uuid::new_v4().to_string();
            let encoded = encoded_image(format, 3);
            let (created, receipt) = upload(
                &store,
                &sid,
                &capture,
                input(&id, &encoded, "password=synthetic"),
            )
            .unwrap();
            assert!(created);
            assert_eq!(receipt["alt"], "[REDACTED]");
            assert_eq!(receipt["width"], 3);
            assert_eq!(receipt["height"], 2);
            assert_eq!(
                upload(
                    &store,
                    &sid,
                    &capture,
                    input(&id, &encoded, "password=synthetic")
                )
                .unwrap(),
                (false, receipt.clone())
            );
            assert_eq!(
                upload(
                    &store,
                    &sid,
                    &capture,
                    input(&id, &encoded, "changed caption")
                )
                .unwrap_err()
                .status,
                409
            );
            let (bytes, digest, media) =
                asset(&store, &sid, &capture, receipt["id"].as_str().unwrap()).unwrap();
            assert_eq!(media, "image/png");
            assert_eq!(hash(&bytes), digest);
            assert!(bytes.starts_with(b"\x89PNG\r\n\x1a\n"));
            assert!(!String::from_utf8_lossy(&bytes).contains("SYNTHETIC INPUT TRAILING SECRET"));
        }
        let conn = store.connection().unwrap();
        assert_eq!(
            conn.query_row(
                "SELECT manifest FROM feedback_captures WHERE id=?1",
                [&capture],
                |r| r.get::<_, String>(0)
            )
            .unwrap(),
            before
        );
        assert_eq!(
            conn.query_row("SELECT count(*) FROM events", [], |r| r.get::<_, u64>(0))
                .unwrap(),
            0
        );
    }

    #[test]
    fn selected_images_are_explicit_capture_scoped_and_use_generated_names() {
        let (_dir, store, sid, capture) = setup();
        let encoded = encoded_image(ImageFormat::Png, 2);
        let first = upload(
            &store,
            &sid,
            &capture,
            input(&Uuid::new_v4().to_string(), &encoded, "first"),
        )
        .unwrap()
        .1["id"]
            .as_str()
            .unwrap()
            .to_owned();
        upload(
            &store,
            &sid,
            &capture,
            input(&Uuid::new_v4().to_string(), &encoded, "unselected"),
        )
        .unwrap();
        let other_capture = Uuid::new_v4().to_string();
        add_capture(&store, &sid, &other_capture);
        let other_sid = store.create_session().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned();
        assert_eq!(
            asset(&store, &other_sid, &capture, &first)
                .unwrap_err()
                .status,
            404
        );
        assert_eq!(
            asset(&store, &sid, &other_capture, &first)
                .unwrap_err()
                .status,
            404
        );
        let conn = store.connection().unwrap();
        let (empty, _) = selected(&conn, &sid, &capture, &[], 1).unwrap();
        assert!(empty.is_empty());
        let (files, summary) =
            selected(&conn, &sid, &capture, std::slice::from_ref(&first), 3).unwrap();
        assert_eq!(
            files.iter().map(|f| f.0.as_str()).collect::<Vec<_>>(),
            vec!["evidence/0003.json", "evidence/0003.png"]
        );
        assert_eq!(summary["selected_image_count"], 1);
        assert!(!String::from_utf8_lossy(&files[0].1).contains("unselected"));
        assert!(selected(&conn, &sid, &capture, &[first.clone(), first.clone()], 1).is_err());
        assert_eq!(
            selected(&conn, &sid, &other_capture, std::slice::from_ref(&first), 1)
                .unwrap_err()
                .status,
            422
        );
        assert!(selected(&conn, &sid, &capture, std::slice::from_ref(&first), 0).is_err());
    }

    #[test]
    fn invalid_inputs_and_capture_count_limit_never_add_rows() {
        let (_dir, store, sid, capture) = setup();
        let id = Uuid::new_v4().to_string();
        for encoded in [
            "not base64".to_owned(),
            STANDARD.encode(b"not an image"),
            encoded_image(ImageFormat::Png, 2049),
            "A".repeat(MAX_IMAGE_BYTES.div_ceil(3) * 4 + 1),
        ] {
            assert!(upload(&store, &sid, &capture, input(&id, &encoded, "caption")).is_err());
        }
        assert_eq!(
            store
                .connection()
                .unwrap()
                .query_row("SELECT count(*) FROM feedback_images", [], |r| r
                    .get::<_, u64>(0))
                .unwrap(),
            0
        );
        let encoded = encoded_image(ImageFormat::Png, 2);
        for _ in 0..4 {
            upload(
                &store,
                &sid,
                &capture,
                input(&Uuid::new_v4().to_string(), &encoded, "caption"),
            )
            .unwrap();
        }
        assert_eq!(
            upload(
                &store,
                &sid,
                &capture,
                input(&Uuid::new_v4().to_string(), &encoded, "caption")
            )
            .unwrap_err()
            .status,
            422
        );
        assert_eq!(
            store
                .connection()
                .unwrap()
                .query_row("SELECT count(*) FROM feedback_images", [], |r| r
                    .get::<_, u64>(0))
                .unwrap(),
            4
        );
        assert!(serde_json::from_value::<UploadInput>(json!({"submission_id":id,"alt":"caption","data_base64":encoded,"url":"https://example.invalid/image.png"})).is_err());
    }

    #[test]
    fn capture_byte_budget_is_checked_before_a_new_image_is_inserted() {
        let (_dir, store, _sid, capture) = setup();
        let conn = store.connection().unwrap();
        // A storage-only quota fixture avoids generating or decoding large images.
        conn.execute("INSERT INTO feedback_images(id,capture_id,submission_id,request_sha256,alt,content,sha256,media_type,width,height) VALUES (?1,?2,?1,'synthetic','synthetic',zeroblob(?3),'synthetic','image/png',1,1)",params![Uuid::new_v4().to_string(),capture,MAX_TOTAL_BYTES]).unwrap();
        assert!(budget(&conn, &capture, 1).is_err());
        assert_eq!(
            conn.query_row("SELECT count(*) FROM feedback_images", [], |r| r
                .get::<_, u64>(0))
                .unwrap(),
            1
        );
    }

    #[test]
    fn altered_stored_image_or_dimensions_are_rejected() {
        let (_dir, store, sid, capture) = setup();
        let encoded = encoded_image(ImageFormat::Png, 2);
        let image = upload(
            &store,
            &sid,
            &capture,
            input(&Uuid::new_v4().to_string(), &encoded, "caption"),
        )
        .unwrap()
        .1["id"]
            .as_str()
            .unwrap()
            .to_owned();
        {
            let conn = store.connection().unwrap();
            conn.execute("DROP TRIGGER immutable_feedback_image_update", [])
                .unwrap();
            conn.execute("UPDATE feedback_images SET width=7 WHERE id=?1", [&image])
                .unwrap();
        }
        assert_eq!(
            asset(&store, &sid, &capture, &image).unwrap_err().code,
            "feedback_image_mismatch"
        );
    }
}
