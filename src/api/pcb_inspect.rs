//! Read-only projection of a saved pick on a pinned or locally registered root.
use super::{
    Body, CadWorker, no_store,
    pcb_trial::{import, rect},
    run,
};
use crate::{
    contract::{CadReviewInput, EntityKind, GeometryReference},
    conversation::saved_attachment,
    message_source, snapshot,
    store::{Error, Result, Store},
};
use axum::{
    Extension, Json, Router,
    extract::{DefaultBodyLimit, Path, State},
    middleware,
    routing::post,
};
use serde::Deserialize;
use serde_json::{Value, json};
use std::sync::Arc;

// Pinned to the public FreeCAD 1.0 fixture's root, not its per-export FCStd
// timestamp or preview ID. A matching label or a supplied sidecar is insufficient.
const ROOT_BREP: &str = "063c4c58f635a04fc3ec57f9b49581667d63e5019d143d4783b947b14aa93647";
const ROOT_SOURCE: &str = "e8537b6482c02cd7ce2b687973a1f1b469e7a1384b2e7666cd19e860008a6c92";
const READBACK: &str = "e910c264cdfb41c23e6670be102a8d79b1003974efc308337dc5fd55059e9821";

const R1_BREP: &str = "29bffeb890a03fdbccf900a398cb2c39f501b7256d06967e32df653d017cf8d3";
const R1_SOURCE: &str = "f9dc188de937bd4dd06546203c985ac62ac027080e0df08d8d4abea7c5dcc3c0";
const R1_READBACK: &str = "1ce2c976b6ec2828a7c29cdb922e99ffe95aac84971e75e90bfb5981034e5c55";

const POCKET_BREP: &str = "b67e2d9ebfc48b871e7b35d27958d93d5a298876207f2efc4b144cebfb03979c";
const POCKET_SOURCE: &str = "380248afc74e7d38ef616069e24475863457af117d8e7c17dcfc74b20092e469";
const POCKET_READBACK: &str = "233e2efb6209e9d5d339742cc67d8c5e7c421373ef9c5afdb2c42181fcff1ec7";
pub(super) const POCKET_FCSTD: &str =
    "306020ed8e32439d9e211ee474dcdd59bb95dcfc9c43bcc68771ea9c675c7c85";
pub(super) const POCKET_AREA_MM2: f64 = 1633.28731506694;

// A feature is not necessarily a part. These are the only admissible
// projections, including the face elevation rather than the driver's value.
pub(super) struct Increment {
    pub name: &'static str,
    pub range: [f64; 2],
    pub effect: i8,
    pub dependents: &'static [&'static str],
}

pub(super) struct Profile {
    pub feature: &'static str,
    pub part: &'static str,
    pub z: f64,
    pub increment: Option<Increment>,
    pins: Option<(&'static str, &'static str)>,
}

pub(super) fn profile(identity: &Value) -> Result<Profile> {
    let (part, version, brep, profile) = match identity["model_uid"].as_str() {
        Some("public-freecad-pcb") => (
            "pcb-assembly",
            "pcb-v1",
            ROOT_BREP,
            Profile {
                feature: "Board",
                part: "Board",
                z: 12.6,
                pins: Some((ROOT_SOURCE, READBACK)),
                // BoardX requires separate assembly direction and clearance facts.
                increment: None,
            },
        ),
        Some("public-review-fixture-r1") => (
            "fixture-assembly",
            "r1-native-v1",
            R1_BREP,
            Profile {
                feature: "left",
                part: "left",
                z: 13.,
                pins: Some((R1_SOURCE, R1_READBACK)),
                increment: Some(Increment {
                    name: "Left.Height",
                    range: [10., 11.],
                    effect: 1,
                    dependents: &[],
                }),
            },
        ),
        Some("public-freecad-partdesign") => (
            "Body",
            "partdesign-v1",
            POCKET_BREP,
            Profile {
                feature: "Pocket",
                part: "Body",
                z: -15.,
                pins: Some((POCKET_SOURCE, POCKET_READBACK)),
                increment: Some(Increment {
                    name: "Pocket.Length",
                    range: [15., 17.],
                    effect: -1,
                    dependents: &["Pocket001", "Pocket002"],
                }),
            },
        ),
        _ => return Err(Error::reference("Expected a supported fixture")),
    };
    if identity["part_id"] != part
        || identity["version"] != version
        || identity["geometry_sha256"] != brep
    {
        return Err(Error::reference("Expected the pinned public fixture root"));
    }
    Ok(profile)
}

// Only server-frozen observations reach this function. The private ledger
// supplies the binding and is checked again before admission and execution.
pub(super) fn selected_profile(identity: &Value, binding: &Value) -> Result<Profile> {
    if identity["version"] != rect::KIND {
        return profile(identity);
    }
    let uid = identity["model_uid"]
        .as_str()
        .and_then(|value| value.strip_prefix("local-pocket-"))
        .ok_or_else(super::pcb_trial::stale)?;
    if !rect::identity(identity, uid, rect::KIND) {
        return Err(super::pcb_trial::stale());
    }
    let b = rect::Binding::read(binding)?;
    Ok(Profile {
        feature: "Pocket",
        part: "Body",
        z: -b.depth(),
        pins: None,
        increment: Some(Increment {
            name: "Pocket.Length",
            range: [b.depth(), b.maximum()],
            effect: -1,
            dependents: &[],
        }),
    })
}

// Match the unique semantic floor in the archived single-solid index.
// Neither the face ordinal nor a label supplied in provenance is sufficient.
fn pocket_floor(
    store: &Store,
    pid: &str,
    manifest: &Value,
    proof: &Value,
    native: &Value,
) -> Result<()> {
    let bad = || Error::reference("Expected the pinned PartDesign pocket floor");
    let files = &manifest["artifacts"];
    let fcstd = store.artifact(pid, "model.FCStd")?.0;
    let index_bytes = store.artifact(pid, "geometry-index.json")?.0;
    let index: Value = serde_json::from_slice(&index_bytes)?;
    let identity = &manifest["identity"];
    let reference = &proof["pocket_floor_reference"];
    if fcstd.len() != 51794
        || snapshot::hash(&fcstd) != POCKET_FCSTD
        || files["model.FCStd"]["sha256"] != POCKET_FCSTD
        || files["model.brep"]["sha256"] != POCKET_BREP
        || files["readback.json"]["sha256"] != POCKET_READBACK
        || files["geometry-index.json"]["sha256"] != snapshot::hash(&index_bytes)
        || native["native_file_sha256"] != POCKET_FCSTD
        || native["type"] != "Length"
        || native["feature"] != "Pocket"
        || native["part_id"] != "Body"
        || native["pocket_depth_mm"].as_f64() != Some(15.)
        || native["floor_z_mm"].as_f64() != Some(-15.)
        || manifest["parameters"] != json!({"units":"mm","pocket_depth_mm":15.0})
        || proof["root_fcstd_sha256"] != POCKET_FCSTD
        || proof["driver"] != "Pocket.Length"
        || proof["feature"] != "Pocket"
    {
        return Err(bad());
    }
    check_pocket_floor(&index, identity, reference, 15.)
}

// Both ends of a trial must retain exactly one floor of the same profile.
// Resolve the child reference on its own index, never by the root's ordinal.
pub(super) fn check_pocket_floor(
    index: &Value,
    identity: &Value,
    reference: &Value,
    depth: f64,
) -> Result<()> {
    let bad = || Error::reference("Expected a unique Pocket floor at the bound depth");
    if identity["part_id"] != "Body"
        || reference["kind"] != "face"
        || index.get("parts").is_some()
        || index["identity"] != *identity
        || index["edges"].as_array().map(Vec::len) != Some(63)
        || [
            "model_uid",
            "version",
            "part_id",
            "preview_id",
            "geometry_sha256",
        ]
        .iter()
        .any(|key| reference[*key] != identity[*key])
    {
        return Err(bad());
    }
    let faces = index["faces"].as_array().ok_or_else(bad)?;
    let mut floors = faces.iter().filter(|row| {
        let face = &row["description"];
        face["geometry_type"] == "PLANE"
            && face["area_mm2"]
                .as_f64()
                .is_some_and(|area| (area - POCKET_AREA_MM2).abs() < 1e-5)
            && [("min", [-45., -10., -depth]), ("max", [55., 10., -depth])]
                .iter()
                .all(|(side, expected)| {
                    expected.iter().enumerate().all(|(axis, n)| {
                        face["bbox_mm"][*side][axis]
                            .as_f64()
                            .is_some_and(|v| (v - n).abs() < 1e-5)
                    })
                })
    });
    let floor = floors.next().ok_or_else(bad)?;
    if faces.len() != 23
        || floors.next().is_some()
        || floor["reference"] != *reference
        || floor["element_id"] != reference["element_id"]
    {
        return Err(bad());
    }
    Ok(())
}

pub(super) fn routes(store: Arc<Store>, worker: Arc<CadWorker>) -> Router {
    Router::new()
        .route("/v1/sessions/{id}/pcb-inspect", post(inspect))
        .layer(DefaultBodyLimit::max(2048))
        .layer(middleware::from_fn(no_store))
        .layer(Extension(worker))
        .with_state(store)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Input {
    message_id: i64,
    attachment_id: String,
    reference: GeometryReference,
    manifest_sha256: String,
}

fn current(store: &Store, sid: &str, pid: &str, revision: &Value) -> Result<()> {
    let session = store.session(sid)?;
    if session["current_preview_id"] != pid
        || session["input_revision"] != *revision
        || session["state"] != "idle"
    {
        return Err(Error::new(
            409,
            "stale_selection",
            "Select the current idle version",
        ));
    }
    Ok(())
}

fn bind(store: &Store, sid: &str, input: Input) -> Result<(Value, CadReviewInput)> {
    let (attachment, message) = {
        let conn = store.connection()?;
        let saved = saved_attachment(&conn, sid, input.message_id, &input.attachment_id)?;
        (
            saved,
            message_source::decorate(&conn, json!({"id":input.message_id}))?,
        )
    };
    resolve(store, sid, input, &attachment, &message["source_context"])
}

// A new root is projected before its INSERT, using the exact frozen attachment
// that will be stored. The transaction assigns its real message id.
fn resolve(
    store: &Store,
    sid: &str,
    input: Input,
    attachment: &Value,
    context: &Value,
) -> Result<(Value, CadReviewInput)> {
    let pid = &input.reference.preview_id;
    let capture = &attachment["source"];
    if attachment["preview_id"] != *pid
        || capture["kind"] != "annotation"
        || input.reference.kind != EntityKind::Face
        || capture["annotation"]["reference"] != json!(input.reference)
        || context["base_preview_id"] != *pid
        || !context["clarification_of"].is_null()
    {
        return Err(Error::reference(
            "Expected the saved face and its selected source",
        ));
    }
    current(store, sid, pid, &context["expected_input_revision"])?;
    let preview = store.preview(pid)?;
    let identity = &preview["cad_identity"];
    if preview["session_id"] != sid
        || preview["binding_status"] != "bound"
        || preview["snapshot"]["manifest_sha256"] != input.manifest_sha256
        || !context["source_commit_id"].is_string()
        || preview["source_commit_id"] != context["source_commit_id"]
    {
        return Err(Error::new(
            409,
            "source_target_mismatch",
            "Selected archive changed",
        ));
    }
    let registered = if identity["version"] == rect::KIND {
        let record =
            import::registered(&*store.connection()?, sid)?.ok_or_else(super::pcb_trial::stale)?;
        if record["receipt"]["selected_root"]["preview_id"] != *pid
            || record["version"]["identity"] != *identity
            || record["version"]["manifest_sha256"] != input.manifest_sha256
        {
            return Err(super::pcb_trial::stale());
        }
        record
    } else {
        Value::Null
    };
    let profile = selected_profile(identity, &registered["binding"])?;
    let r1 = profile.feature == "left";
    let pocket = profile.feature == "Pocket";
    if !preview["base_preview_id"].is_null() {
        return Err(Error::reference("Expected the pinned public fixture root"));
    }
    if pocket && capture["annotation"]["id"] != input.attachment_id {
        return Err(Error::reference(
            "Expected the original annotation identifier",
        ));
    }
    // source-version verifies the pinned Git tree, manifest and source inventory.
    let source = store.preview_source(pid)?;
    let manifest_bytes = store.artifact(pid, "manifest.json")?.0;
    let manifest: Value = serde_json::from_slice(&manifest_bytes)?;
    let readback = store.artifact(pid, "readback.json")?.0;
    let proof_bytes = store.artifact(pid, "provenance.json")?.0;
    let proof: Value = serde_json::from_slice(&proof_bytes)?;
    if source["source"]["source_commit_id"] != context["source_commit_id"]
        || snapshot::hash(&manifest_bytes) != input.manifest_sha256
        || manifest["artifacts"]["provenance.json"]["sha256"] != snapshot::hash(&proof_bytes)
        || manifest["identity"] != *identity
        || manifest["parameters"] != preview["parameters"]
        || match profile.pins {
            Some((source, expected)) => {
                manifest["source"]["sha256"] != source || snapshot::hash(&readback) != expected
            }
            None => {
                manifest["source"]["sha256"] != registered["source_sha256"]
                    || snapshot::hash(&readback) != registered["readback_sha256"]
                    || manifest["artifacts"]["readback.json"]["sha256"]
                        != registered["readback_sha256"]
                    || proof["binding"] != registered["binding"]
                    || proof["pocket_floor_reference"] != registered["floor"]
            }
        }
        || !proof["parent"].is_null()
        || !proof["mark"].is_null()
    {
        return Err(Error::reference(
            "Expected the original public fixture source",
        ));
    }
    let native: Value = serde_json::from_slice(&readback)?;
    // Compare the CAD worker’s resolved face to this declaration after projection.
    let (reference, axis, value, dependents, missing) = if !registered.is_null() {
        let b = rect::Binding::read(&registered["binding"])?;
        let fcstd = store.artifact(pid, "model.FCStd")?.0;
        let index = store.artifact(pid, "geometry-index.json")?.0;
        if snapshot::hash(&fcstd) != registered["version"]["fcstd_sha256"]
            || native["native_file_sha256"] != registered["version"]["fcstd_sha256"]
            || snapshot::hash(&index) != manifest["artifacts"]["geometry-index.json"]["sha256"]
            || native["pocket_depth_mm"].as_f64() != Some(b.depth())
        {
            return Err(super::pcb_trial::stale());
        }
        b.floor(
            &serde_json::from_slice(&index)?,
            identity,
            &registered["floor"],
            b.depth(),
        )?;
        (
            &registered["floor"],
            "Z",
            &native["pocket_depth_mm"],
            Vec::new(),
            vec!["operand_mm"],
        )
    } else if pocket {
        pocket_floor(store, pid, &manifest, &proof, &native)?;
        (
            &proof["pocket_floor_reference"],
            "Z",
            &native["pocket_depth_mm"],
            vec!["Pocket001", "Pocket002"],
            vec!["operand_mm"],
        )
    } else if r1 {
        if proof["driver"] != "Left.Height"
            || proof["left_top_reference"]["part_id"] != "left"
            || native["left_height_mm"] != manifest["parameters"]["left_height_mm"]
            || native["left_top_mm"] != 13.0
        {
            return Err(Error::reference("Expected the declared left pillar"));
        }
        (
            &proof["left_top_reference"],
            "Z",
            &native["left_height_mm"],
            Vec::new(),
            vec!["operand_mm"],
        )
    } else {
        let board = &proof["selections"]["Board"];
        if proof["driver"] != "Layout.BoardX"
            || proof.get("clearance") != Some(&Value::Null)
            || native["board_x_mm"] != manifest["parameters"]["board_x_mm"]
            || board["feature"] != "Board"
            || board["reference"]["part_id"] != "Board"
        {
            return Err(Error::reference("Expected the declared board pick"));
        }
        let dependents: Vec<_> = native["expressions"]
            .as_object()
            .ok_or_else(Error::missing)?
            .keys()
            .filter(|name| *name != "Board")
            .map(String::as_str)
            .collect();
        (
            &board["reference"],
            "X",
            &native["board_x_mm"],
            dependents,
            vec!["harness_insertion_envelope_mm", "minimum_gap_mm"],
        )
    };
    let point_mm = serde_json::from_value(capture["view"]["point"].clone())
        .map_err(|_| Error::reference("The message needs a saved 3D pick"))?;
    let mut bound = json!({
        "intent":"inspect", "session_id":sid, "message_id":input.message_id, "attachment_id":input.attachment_id,
        "source_context":context, "manifest_sha256":input.manifest_sha256,
        "cad_identity":identity, "reference":input.reference, "cad_reference":reference,
        "feature":profile.feature, "driver":{"name":proof["driver"],"value_mm":value,
            "frame":"assembly","axis":axis,"dependents":dependents},
        "missing_measurements":missing,
        "write_supported":false,
    });
    if !registered.is_null() {
        bound["binding"] = registered["binding"].clone();
        bound["driver"]["value_mm"] = json!(-profile.z);
    }
    Ok((
        bound,
        CadReviewInput::PickDirection {
            reference: input.reference,
            point_mm,
            max_distance_mm: 0.05,
        },
    ))
}

async fn inspect(
    State(store): State<Arc<Store>>,
    Extension(worker): Extension<Arc<CadWorker>>,
    Path(sid): Path<String>,
    Body(input): Body<Input>,
) -> Result<Json<Value>> {
    let session = sid.clone();
    let bound = run(store.clone(), move |s| bind(s, &session, input)).await?;
    // The local producer reprojects a saved pick here and compares the
    // entire inspection. Only the separate Inquiry allowlist goes to HTTPS.
    project(store, &worker, sid, bound).await.map(Json)
}

pub(super) async fn project_message(
    store: Arc<Store>,
    worker: &CadWorker,
    sid: String,
    attachment: Value,
    context: Value,
    manifest_sha256: String,
) -> Result<Value> {
    let session = sid.clone();
    let bound = run(store.clone(), move |s| {
        let input = Input {
            message_id: 0,
            attachment_id: attachment["id"]
                .as_str()
                .ok_or_else(Error::missing)?
                .to_owned(),
            reference: serde_json::from_value(
                attachment["source"]["annotation"]["reference"].clone(),
            )
            .map_err(|_| Error::reference("Expected an archived face annotation"))?,
            manifest_sha256,
        };
        resolve(s, &session, input, &attachment, &context)
    })
    .await?;
    project(store, worker, sid, bound).await
}

async fn project(
    store: Arc<Store>,
    worker: &CadWorker,
    sid: String,
    (mut result, query): (Value, CadReviewInput),
) -> Result<Value> {
    let pid = result["reference"]["preview_id"]
        .as_str()
        .ok_or_else(Error::missing)?
        .to_owned();
    // Existing pick_direction resolves the API reference and checks the BREP,
    // index and artifact hashes. Never rebuild a model or execute archived files.
    let reply = worker.query(store.clone(), pid.clone(), query).await?;
    let pick = &reply["result"];
    let profile = selected_profile(&result["cad_identity"], &result["binding"])?;
    if reply["cad_identity"] != result["cad_identity"]
        || pick["reference"] != result["cad_reference"]
        || pick["reference"]["part_id"] != profile.part
        || result["feature"] != profile.feature
        || pick["direction_kind"] != "face_normal"
        || pick["direction"] != json!([0.0, 0.0, 1.0])
        || if rect::dynamic(&result) {
            !rect::Binding::read(&result["binding"])?.anchor(
                &serde_json::from_value(pick["point_mm"].clone())
                    .map_err(|_| super::pcb_trial::stale())?,
            )
        } else {
            pick["point_mm"][2].as_f64() != Some(profile.z)
        }
    {
        return Err(Error::reference("Pick is not on the declared face"));
    }
    let revision = result["source_context"]["expected_input_revision"].clone();
    run(store, move |s| current(s, &sid, &pid, &revision)).await?;
    result["anchor_mm"] = pick["point_mm"].clone();
    result["normal"] = pick["direction"].clone();
    Ok(result)
}
