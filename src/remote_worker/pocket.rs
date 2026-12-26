//! An editable pocket is an immutable result of this Worker's installed
//! producer. A look-alike file, user upload or private trial is not a source.
use super::*;
use crate::rect_pocket::{self as rect, Binding, artifact, artifact_json};

pub(crate) const EDIT: &str = "rect-pocket-edit-v1";

fn stale() -> Error {
    Error::reference("无法核对所选盲槽板的版本和槽深，请重新选择工作台生成的归档。")
}

pub(crate) fn selected(conn: &Connection, base: &str) -> Result<Option<Value>> {
    let Some((aid, parent, checkpoint, identity, manifest, native, commit, depth)) = conn
        .query_row(
            "SELECT a.id,a.base_preview_id,a.checkpoint,s.cad_identity,s.manifest_sha256,f.sha256,
                g.commit_id,json_extract(p.parameters,'$.pocket_depth_mm')
         FROM previews p JOIN attempts a ON a.id=p.attempt_id AND a.session_id=p.session_id
         JOIN remote_worker_jobs j ON j.attempt_id=a.id
         JOIN preview_snapshots s ON s.preview_id=p.id
         JOIN preview_source_commits g ON g.preview_id=p.id
         JOIN snapshot_artifacts f ON f.preview_id=p.id AND f.name='model.FCStd'
         WHERE p.id=?1 AND a.state='completed' AND p.base_preview_id IS a.base_preview_id
           AND j.kind='initial_rect_pocket' AND j.state='settled'",
            [base],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, Option<String>>(1)?,
                    crate::store::parse(r.get(2)?)?,
                    crate::store::parse(r.get(3)?)?,
                    r.get::<_, String>(4)?,
                    r.get::<_, String>(5)?,
                    r.get::<_, String>(6)?,
                    r.get::<_, f64>(7)?,
                ))
            },
        )
        .optional()?
    else {
        return Ok(None);
    };
    let version = json!({"identity":identity,"manifest_sha256":manifest,"fcstd_sha256":native});
    let project = &checkpoint["project"];
    let (binding, root, origin) = if let Some(parent) = parent {
        let root = &project["root_version"];
        let uid = root["identity"]["model_uid"]
            .as_str()
            .and_then(|s| s.strip_prefix("local-pocket-"))
            .ok_or_else(stale)?;
        if checkpoint["schema"] != EDIT
            || project["request_id"] != aid
            || project["base_preview_id"] != parent
            || project["after_mm"].as_f64() != Some(depth)
            || !rect::identity(&identity, uid, rect::CHILD)
        {
            return Err(stale());
        }
        (
            Binding::read(&project["inspection"]["binding"])?,
            root.clone(),
            json!({"kind":"candidate","request_id":aid,"candidate_id":identity["preview_id"],"manifest_sha256":manifest}),
        )
    } else {
        let binding = Binding::read(project)?;
        if checkpoint["schema"] != rect::CREATE_KIND
            || !rect::identity(&identity, &aid, rect::KIND)
            || binding.depth() != depth
        {
            return Err(stale());
        }
        (binding, version.clone(), Value::Null)
    };
    if Binding::created(binding.dims100)? != binding
        || !rect::digest(&version["fcstd_sha256"])
        || !rect::digest(&version["manifest_sha256"])
    {
        return Err(stale());
    }
    Ok(Some(
        json!({"base_preview_id":base, "source_commit_id":commit, "root_version":root,
        "source_version":version,"origin":origin,"before_mm":depth,
        "inspection":{"binding":binding}}),
    ))
}

pub(crate) fn plan(conn: &Connection, row: &Value, after: f64) -> Result<Value> {
    let base = row["base_preview_id"].as_str().ok_or_else(stale)?;
    let mut plan = selected(conn, base)?.ok_or_else(stale)?;
    let source = row["goal"]
        .as_str()
        .and_then(crate::source_edit::SourceGoal::read)
        .ok_or_else(stale)?;
    let binding = Binding::read(&plan["inspection"]["binding"])?;
    let before = plan["before_mm"].as_f64().ok_or_else(stale)?;
    let target = rect::units(after)?;
    if plan["source_commit_id"] != source.source_commit_id
        || source.message.is_none()
        || source.parameter.is_some()
        || after <= before
        || target >= binding.dims100[2] - 100
    {
        return Err(stale());
    }
    plan["request_id"] = row["id"].clone();
    plan["after_mm"] = json!(after);
    Ok(plan)
}

pub(super) fn frozen(conn: &Connection, row: &Value) -> Result<Value> {
    let saved = &row["checkpoint"]["project"];
    let actual = plan(conn, row, saved["after_mm"].as_f64().ok_or_else(stale)?)?;
    if row["checkpoint"]["schema"] != EDIT || &actual != saved {
        return Err(stale());
    }
    Ok(actual)
}

pub(super) fn validate(plan: &Value, snapshot: &crate::snapshot::ValidatedSnapshot) -> Result<()> {
    let parent = &plan["source_version"];
    let uid = parent["identity"]["model_uid"]
        .as_str()
        .and_then(|s| s.strip_prefix("local-pocket-"))
        .ok_or_else(stale)?;
    let proof = artifact_json(snapshot, "provenance.json")?;
    let diff = artifact_json(snapshot, "diff/diff.json")?;
    let binding = Binding::read(&plan["inspection"]["binding"])?;
    let after = plan["after_mm"].as_f64().ok_or_else(stale)?;
    let native = artifact(snapshot, "model.FCStd")?;
    if !rect::identity(&snapshot.identity, uid, rect::CHILD)
        || proof["mark"] != *plan
        || proof["parent"] != *parent
        || diff["before"] != parent["identity"]
        || diff["after"] != snapshot.identity
        || snapshot.manifest["base_preview_id"] != parent["identity"]["preview_id"]
        || snapshot.identity["geometry_sha256"] != artifact(snapshot, "model.brep")?.sha256
        || snapshot.manifest["artifacts"]["model.FCStd"]["sha256"] != native.sha256
    {
        return Err(stale());
    }
    let result = json!({"version":{"identity":snapshot.identity,"fcstd_sha256":native.sha256},
        "parent":parent,"origin":plan["origin"],"before_mm":plan["before_mm"],
        "pocket_depth_mm":after,"floor_z_mm":-after,"removed_mm3":proof["removed_mm3"]});
    binding.check_child_manifest(&snapshot.manifest, after)?;
    binding.check_child(
        &result,
        &proof,
        &artifact_json(snapshot, "readback.json")?,
        diff["changes"].as_array().ok_or_else(stale)?,
        &artifact_json(snapshot, "geometry-index.json")?,
        after,
    )
}
