//! Numeric contract for a reconstructed rectangular blind pocket. The shape
//! description is evidence, never an authorization. Authority comes from the
//! frozen Worker job or the separately admitted private import.
use crate::{snapshot::ValidatedSnapshot, store::Result};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use uuid::Uuid;

pub(crate) mod dimensions;

pub(crate) const CREATE_KIND: &str = "rect-pocket-create-v1";

fn is_digest(v: &str) -> bool {
    v.len() == 64
        && v.bytes()
            .all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f'))
}
#[cfg(feature = "pcb-inspect")]
use crate::api::pcb_trial::stale;
#[cfg(not(feature = "pcb-inspect"))]
fn stale() -> crate::store::Error {
    crate::store::Error::new(
        422,
        "pocket_binding",
        "盲槽尺寸或归档与本次创建请求不一致。",
    )
}
pub(crate) const KIND: &str = "rect-pocket-v1";
pub(crate) const CHILD: &str = "rect-pocket-v2";

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Binding {
    kind: String,
    pub(crate) input_sha256: String,
    chain_sha256: String,
    pub(crate) dims100: [i64; 8],
}

#[cfg(any(test, feature = "pcb-inspect"))]
pub(crate) fn dynamic(pick: &Value) -> bool {
    pick["cad_identity"]["version"] == KIND
}

pub(crate) fn digest(v: &Value) -> bool {
    v.as_str().is_some_and(is_digest)
}

fn mm(x: i64) -> f64 {
    x as f64 / 100.
}
pub(crate) fn units(x: f64) -> Result<i64> {
    let n = (x * 100.).round() as i64;
    if x != mm(n) || !(1..=4900).contains(&n) {
        return Err(stale());
    }
    Ok(n)
}

fn near(actual: &Value, expected: f64, tolerance: f64) -> bool {
    actual
        .as_f64()
        .is_some_and(|v| (v - expected).abs() <= tolerance)
}

fn bbox_matches(bbox: &Value, min: [f64; 3], max: [f64; 3]) -> bool {
    [("min", min), ("max", max)].iter().all(|(key, p)| {
        bbox[*key]
            .as_array()
            .is_some_and(|a| a.len() == 3 && a.iter().zip(p).all(|(v, n)| near(v, *n, 1e-5)))
    })
}

pub(crate) fn identity(id: &Value, request: &str, version: &str) -> bool {
    Uuid::parse_str(request).is_ok_and(|v| v.to_string() == request)
        && id.as_object().is_some_and(|v| v.len() == 5)
        && id["model_uid"] == format!("local-pocket-{request}")
        && id["part_id"] == "Body"
        && id["version"] == version
        && digest(&id["geometry_sha256"])
        && id["preview_id"]
            .as_str()
            .and_then(|p| p.strip_prefix("preview-"))
            .is_some_and(is_digest)
}

impl Binding {
    // Creation uses the fixed PartDesign chain and a specification digest.
    // The uploaded-document path keeps its own chain and byte digest.
    pub(crate) fn created(dims100: [i64; 8]) -> Result<Self> {
        use crate::snapshot::hash;
        Self::read(&json!({
            "kind": KIND, "dims100": dims100,
            "input_sha256": hash(&serde_json::to_vec(&(CREATE_KIND, dims100))?),
            // archive.fingerprint uses Python's default separators.
            "chain_sha256": hash(br#"["Body", "Stock", "Sketch", "Pocket"]"#)
        }))
    }

    pub(crate) fn read(v: &Value) -> Result<Self> {
        let b: Self = serde_json::from_value(v.clone()).map_err(|_| stale())?;
        let [l, w, t, x, y, dx, dy, d] = b.dims100;
        if b.kind != KIND
            || !is_digest(&b.input_sha256)
            || !is_digest(&b.chain_sha256)
            || !(1000..=20000).contains(&l)
            || !(1000..=20000).contains(&w)
            || !(300..=5000).contains(&t)
            || ![x, y, dx, dy].iter().all(|n| (100..=20000).contains(n))
            || x + dx + 100 > l
            || y + dy + 100 > w
            || !(10..t - 100).contains(&d)
        {
            return Err(stale());
        }
        Ok(b)
    }
    pub(crate) fn depth(&self) -> f64 {
        mm(self.dims100[7])
    }
    pub(crate) fn maximum(&self) -> f64 {
        mm(self.dims100[2] - 100)
    }
    pub(crate) fn area(&self) -> f64 {
        (self.dims100[5] * self.dims100[6]) as f64 / 10000.
    }
    pub(crate) fn volume(&self) -> f64 {
        let [l, w, t, _, _, dx, dy, d] = self.dims100;
        (l * w * t - dx * dy * d) as f64 / 1_000_000.
    }
    #[cfg(any(test, feature = "pcb-inspect"))]
    pub(crate) fn anchor(&self, p: &[f64; 3]) -> bool {
        let [_, _, _, x, y, dx, dy, _] = self.dims100;
        (p[2] + self.depth()).abs() <= 1e-5
            && p[0] >= mm(x) - 1e-5
            && p[0] <= mm(x + dx) + 1e-5
            && p[1] >= mm(y) - 1e-5
            && p[1] <= mm(y + dy) + 1e-5
    }
    pub(crate) fn floor(
        &self,
        index: &Value,
        id: &Value,
        reference: &Value,
        depth: f64,
    ) -> Result<()> {
        let [_, _, _, x, y, dx, dy, _] = self.dims100;
        let faces = index["faces"].as_array().ok_or_else(stale)?;
        if index.get("parts").is_some()
            || index["identity"] != *id
            || id["part_id"] != "Body"
            || faces.len() != 11
            || index["edges"].as_array().map(Vec::len) != Some(24)
            || reference["kind"] != "face"
            || [
                "preview_id",
                "version",
                "model_uid",
                "part_id",
                "geometry_sha256",
            ]
            .iter()
            .any(|k| reference[*k] != id[*k])
        {
            return Err(stale());
        }
        // The same face number can denote a different floor in a sibling.
        let mut exact = faces.iter().filter(|row| {
            let desc = &row["description"];
            desc["geometry_type"] == "PLANE"
                && near(&desc["area_mm2"], self.area(), 1e-5)
                && bbox_matches(
                    &desc["bbox_mm"],
                    [mm(x), mm(y), -depth],
                    [mm(x + dx), mm(y + dy), -depth],
                )
        });
        let face = exact.next().ok_or_else(stale)?;
        if exact.next().is_some()
            || face["reference"] != *reference
            || face["element_id"] != reference["element_id"]
        {
            return Err(stale());
        }
        Ok(())
    }

    fn native(&self, native: &Value, proof: &Value, version: &Value, depth: f64) -> Result<()> {
        if native["type"] != "Length"
            || native["part_id"] != "Body"
            || native["feature"] != "Pocket"
            || !native["kernel"]["FreeCAD"].is_string()
            || !native["kernel"]["OCC"].is_string()
            || !digest(&version["fcstd_sha256"])
            || version["fcstd_sha256"] == self.input_sha256
            || native["native_file_sha256"] != version["fcstd_sha256"]
            || native["pocket_depth_mm"].as_f64() != Some(depth)
            || !near(&native["floor_z_mm"], -depth, 1e-5)
            || proof["binding"] != json!(self)
            || proof["driver"] != "Pocket.Length"
            || proof["feature"] != "Pocket"
        {
            return Err(stale());
        }
        Ok(())
    }

    // Match the exact archived Y section as an unordered ring of segments.
    // The lower span witnesses stock thickness, the recessed span witnesses
    // depth. Edge ordinals and the orientation of a segment are irrelevant.
    fn center_section(&self, snapshot: &ValidatedSnapshot) -> Result<()> {
        let section = artifact_json(snapshot, "section/section.json")?;
        let plane = &section["plane"];
        let edges = section["edges"].as_array().ok_or_else(stale)?;
        let [l, _, t, x, y, dx, dy, d] = self.dims100;
        let center = (2 * y + dy) as f64 / 200.;
        let vertices = [
            (0, -t),
            (l, -t),
            (l, 0),
            (x + dx, 0),
            (x + dx, -d),
            (x, -d),
            (x, 0),
            (0, 0),
        ];
        if section["schema"] != "cad-plane-section/v1"
            || section["identity"] != snapshot.identity
            || section["status"] != "intersected"
            || section["brep"]["path"] != "section.brep"
            || section["brep"]["sha256"] != artifact(snapshot, "section/section.brep")?.sha256
            || plane["units"] != "mm"
            || !near(&plane["origin"][1], center, 1e-5)
            || !near(&plane["normal"][0], 0., 1e-5)
            || !near(&plane["normal"][2], 0., 1e-5)
            || !plane["normal"][1]
                .as_f64()
                .is_some_and(|v| (v.abs() - 1.).abs() <= 1e-5)
            || edges.len() != vertices.len()
        {
            return Err(stale());
        }
        let matches = |p: &Value, (px, pz): (i64, i64)| {
            near(&p[0], mm(px), 1e-5) && near(&p[1], center, 1e-5) && near(&p[2], mm(pz), 1e-5)
        };
        for (a, b) in vertices
            .into_iter()
            .zip(vertices.into_iter().cycle().skip(1))
        {
            if !edges.iter().any(|e| {
                let (start, end) = (&e["start_mm"], &e["end_mm"]);
                e["geometry_type"] == "LINE"
                    && ((matches(start, a) && matches(end, b))
                        || (matches(start, b) && matches(end, a)))
            }) {
                return Err(stale());
            }
        }
        Ok(())
    }

    pub(crate) fn check_root(
        &self,
        snapshot: &ValidatedSnapshot,
        version: &Value,
        proof: &Value,
    ) -> Result<()> {
        let manifest = &snapshot.manifest;
        let [l, w, t, ..] = self.dims100;
        let native = artifact_json(snapshot, "readback.json")?;
        self.native(&native, proof, version, self.depth())?;
        let files = &manifest["artifacts"];
        if manifest.get("base_preview_id") != Some(&Value::Null)
            || manifest["identity"] != version["identity"]
            || manifest["parameters"].as_object().map(|p| p.len()) != Some(2)
            || manifest["parameters"]["units"] != "mm"
            || manifest["parameters"]["pocket_depth_mm"].as_f64() != Some(self.depth())
            || !near(&manifest["volume_mm3"], self.volume(), 1e-4)
            || !bbox_matches(&manifest["bbox_mm"], [0., 0., -mm(t)], [mm(l), mm(w), 0.])
            || version["manifest_sha256"] != artifact(snapshot, "manifest.json")?.sha256
            || !digest(&manifest["source"]["sha256"])
            || proof.get("parent") != Some(&Value::Null)
            || proof.get("mark") != Some(&Value::Null)
            || proof["root_fcstd_sha256"] != version["fcstd_sha256"]
            || files["model.FCStd"]["sha256"] != version["fcstd_sha256"]
            || snapshot
                .artifacts
                .iter()
                .any(|a| a.sha256 == self.input_sha256)
        {
            return Err(stale());
        }
        declarations(snapshot)?;
        self.center_section(snapshot)?;
        self.floor(
            &artifact_json(snapshot, "geometry-index.json")?,
            &snapshot.identity,
            &proof["pocket_floor_reference"],
            self.depth(),
        )
    }

    pub(crate) fn check_child_manifest(&self, manifest: &Value, after: f64) -> Result<()> {
        let [l, w, t, ..] = self.dims100;
        let volume = self.volume() - self.area() * (after - self.depth());
        if manifest["schema"] != "cad-sample-snapshot/v1"
            || manifest["units"] != json!({"CAD":"mm","STL":"mm","GLB":"m"})
            || manifest["parameters"].as_object().map(|p| p.len()) != Some(2)
            || manifest["parameters"]["units"] != "mm"
            || manifest["parameters"]["pocket_depth_mm"].as_f64() != Some(after)
            || manifest["source"]["path"] != "../source"
            || !digest(&manifest["source"]["sha256"])
            || !near(&manifest["volume_mm3"], volume, 1e-4)
            || !bbox_matches(&manifest["bbox_mm"], [0., 0., -mm(t)], [mm(l), mm(w), 0.])
        {
            return Err(stale());
        }
        Ok(())
    }

    pub(crate) fn check_child(
        &self,
        result: &Value,
        proof: &Value,
        native: &Value,
        changes: &[Value],
        index: &Value,
        after: f64,
    ) -> Result<()> {
        let [change] = changes else {
            return Err(stale());
        };
        let v = &result["version"];
        let parent = &result["parent"];
        let id = &v["identity"];
        let [_, _, _, x, y, dx, dy, _] = self.dims100;
        let region = &change["regions"]["removed"];
        let mut opened = self.dims100;
        let (before, root) = if result["origin"].is_object() {
            let depth = result["before_mm"].as_f64().ok_or_else(stale)?;
            if depth <= self.depth() || parent["identity"]["version"] != CHILD {
                return Err(stale());
            }
            opened[7] = units(depth)?;
            (depth, &proof["mark"]["root_version"])
        } else {
            (self.depth(), parent)
        };
        let removed = self.area() * (after - before);
        self.native(native, proof, v, after)?;
        if after <= before
            || after > self.maximum()
            || units(after).is_err()
            || result["before_mm"].as_f64() != Some(before)
            || proof["expected_old_mm"].as_f64() != Some(before)
            || proof["native_checks"].as_object().map(|m| m.len()) != Some(2)
            || root["fcstd_sha256"] != proof["root_fcstd_sha256"]
            || !digest(&parent["fcstd_sha256"])
            || v["fcstd_sha256"] == parent["fcstd_sha256"]
            || id["geometry_sha256"] == parent["identity"]["geometry_sha256"]
            || id["preview_id"] == parent["identity"]["preview_id"]
            || proof["native_checks"]["dependents"] != json!([])
            || proof["native_checks"]["dims100"] != json!(opened)
            || [proof, result].iter().any(|p| {
                p["pocket_depth_mm"].as_f64() != Some(after)
                    || !near(&p["floor_z_mm"], -after, 1e-5)
                    || !near(&p["removed_mm3"], removed, 1e-4)
            })
            || change["part_id"] != "Body"
            || change["regions"].get("added") != Some(&Value::Null)
            || region["solid_count"] != 1
            || region["brep"] != "removed/model.brep"
            || !near(&region["volume_mm3"], removed, 1e-4)
            || !bbox_matches(
                &region["bbox_mm"],
                [mm(x), mm(y), -after],
                [mm(x + dx), mm(y + dy), -before],
            )
        {
            return Err(stale());
        }
        self.floor(index, id, &proof["pocket_floor_reference"], after)
    }
}

pub(crate) fn artifact<'a>(
    s: &'a ValidatedSnapshot,
    name: &str,
) -> Result<&'a crate::snapshot::Artifact> {
    s.artifacts
        .iter()
        .find(|a| a.name == name)
        .ok_or_else(stale)
}
pub(crate) fn artifact_json(s: &ValidatedSnapshot, name: &str) -> Result<Value> {
    serde_json::from_slice(&artifact(s, name)?.bytes).map_err(|_| stale())
}

// Inventory and file hashes are already checked by snapshot::validate. Limit
// the reconstructed source further to inert constant declarations. No
// interpreter, user path, or uploaded program is consulted.
fn declarations(s: &ValidatedSnapshot) -> Result<()> {
    fn datum(v: &Value) -> bool {
        match v {
            Value::Number(_) => true,
            Value::String(s) => {
                is_digest(s)
                    || matches!(
                        s.as_str(),
                        "mm" | "rect-pocket-v1" | "Pocket.Length" | "Pocket" | "Body"
                    )
            }
            Value::Array(a) => !a.is_empty() && a.iter().all(datum),
            Value::Object(m) => {
                !m.is_empty()
                    && m.iter().all(|(k, v)| {
                        k.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_') && datum(v)
                    })
            }
            _ => false,
        }
    }
    for file in &s.artifacts {
        if let Some(name) = file.name.strip_prefix("source/") {
            match name {
                "model.py" | "inventory.json" => (),
                _ if name.ends_with(".json") && !name.contains('/') => {
                    let data = artifact_json(s, &file.name)?;
                    if !datum(&data)
                        || data
                            .get("pocket_depth_mm")
                            .is_some_and(|v| v.as_f64() != s.parameters["pocket_depth_mm"].as_f64())
                    {
                        return Err(stale());
                    }
                }
                _ => return Err(stale()),
            }
        } else if !matches!(
            file.name.as_str(),
            "manifest.json"
                | "model.brep"
                | "model.stl"
                | "model.glb"
                | "model.FCStd"
                | "geometry-index.json"
                | "readback.json"
                | "provenance.json"
                | "section/section.json"
                | "section/section.brep"
        ) {
            return Err(stale());
        }
    }
    let mut names = std::collections::HashSet::new();
    for line in s
        .source_python
        .lines()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        let (key, rhs) = line.split_once('=').ok_or_else(stale)?;
        let key = key.trim();
        if !key.starts_with(|c: char| c.is_ascii_uppercase())
            || !key
                .bytes()
                .all(|b| b.is_ascii_uppercase() || b.is_ascii_digit() || b == b'_')
            || !names.insert(key)
        {
            return Err(stale());
        }
        let rhs = rhs.trim();
        let owned;
        let rhs = if let Some(tuple) = rhs.strip_prefix('(').and_then(|r| r.strip_suffix(')')) {
            owned = format!("[{}]", tuple.trim_end_matches(','));
            &owned
        } else {
            rhs
        };
        if !serde_json::from_str::<Value>(rhs).is_ok_and(|v| datum(&v))
            && !rhs
                .strip_prefix('\'')
                .and_then(|s| s.strip_suffix('\''))
                .is_some_and(is_digest)
        {
            return Err(stale());
        }
    }
    if names.is_empty() {
        return Err(stale());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn beta() -> Value {
        json!({"kind":KIND,"input_sha256":"a".repeat(64),"chain_sha256":"b".repeat(64),
               "dims100":[6600,4200,900,2700,1700,1900,1200,325]})
    }

    #[test]
    fn selected_import_dimensions_are_exact_positive_hundredths() -> Result<()> {
        for (dims, volume, area, maximum) in [
            (
                [8000, 5000, 1200, 1100, 800, 2500, 1600, 400],
                46400.,
                400.,
                11.,
            ),
            (
                [6600, 4200, 900, 2700, 1700, 1900, 1200, 325],
                24207.,
                228.,
                8.,
            ),
            ([1000, 1000, 300, 100, 100, 800, 800, 199], 172.64, 64., 2.),
        ] {
            let mut v = beta();
            v["dims100"] = json!(dims);
            let b = Binding::read(&v)?;
            assert_eq!((b.volume(), b.area(), b.maximum()), (volume, area, maximum));
            assert_eq!(units(b.depth())?, dims[7]);
        }
        for (index, value) in [
            (0, json!(999)),
            (1, json!(20001)),
            (2, json!(299)),
            (2, json!(5001)),
            (3, json!(i64::MAX)),
            (4, json!(-1)),
            (5, json!(99)),
            (6, json!(99)),
            (5, json!(3801)),
            (6, json!(2401)),
            (7, json!(9)),
            (7, json!(800)),
            (7, json!(325.0)),
            (7, json!(true)),
            (7, json!("325")),
        ] {
            let mut v = beta();
            v["dims100"][index] = value;
            assert!(Binding::read(&v).is_err(), "{v}");
        }
        for bad in [f64::NAN, f64::INFINITY, -0.01, 0., 0.001, 4.751, 49.01] {
            assert!(units(bad).is_err());
        }
        Ok(())
    }

    #[test]
    fn selected_import_rechecks_each_child_floor_depth_and_removed_region() -> Result<()> {
        let b = Binding::read(&beta())?;
        let id = json!({"model_uid":format!("local-pocket-{}",Uuid::new_v4()),
            "part_id":"Body","version":CHILD,"geometry_sha256":"c".repeat(64),
            "preview_id":format!("preview-{}","d".repeat(64))});
        let mut reference = id.clone();
        reference["element_id"] = json!("face-0008");
        reference["kind"] = json!("face");
        let mut faces = vec![Value::Null; 11];
        faces[7] = json!({"element_id":"face-0008","reference":reference,"description":{
           "geometry_type":"PLANE","area_mm2":228.,
           "bbox_mm":{"min":[27.,17.,-4.75],"max":[46.,29.,-4.75]}}});
        // This unit isolates the pocket-specific checks after index and mesh
        // validation. selected_import_api.py exercises complete real indexes.
        let sample = json!({
          "index":{"identity":id,"faces":faces,"edges":vec![Value::Null;24]},
          "proof":{"binding":b,"driver":"Pocket.Length","feature":"Pocket",
              "root_fcstd_sha256":"e".repeat(64),"pocket_floor_reference":reference,
              "native_checks":{"dependents":[],"dims100":b.dims100},
              "expected_old_mm":3.25,"pocket_depth_mm":4.75,"floor_z_mm":-4.75,"removed_mm3":342.},
          "result":{"version":{"identity":id,"fcstd_sha256":"f".repeat(64)},
              "parent":{"fcstd_sha256":"e".repeat(64)},"before_mm":3.25,
              "pocket_depth_mm":4.75,"floor_z_mm":-4.75,"removed_mm3":342.},
          "native":{"type":"Length","feature":"Pocket","part_id":"Body","pocket_depth_mm":4.75,
              "floor_z_mm":-4.75,"native_file_sha256":"f".repeat(64),
              "kernel":{"FreeCAD":"1.0.0","OCC":"7.8.1"}},
          "changes":[{"part_id":"Body","regions":{"added":null,"removed":{
              "brep":"removed/model.brep","solid_count":1,"volume_mm3":342.,
              "bbox_mm":{"min":[27.,17.,-4.75],"max":[46.,29.,-3.25]}}}}]
        });
        let verify = |v: &Value| {
            b.check_child(
                &v["result"],
                &v["proof"],
                &v["native"],
                v["changes"].as_array().unwrap(),
                &v["index"],
                4.75,
            )
        };
        verify(&sample)?;
        for (path, value) in [
            ("/result/before_mm", json!(4.)),
            ("/proof/expected_old_mm", json!(4.)),
            ("/proof/native_checks/dims100/7", json!(475)),
            ("/proof/binding/chain_sha256", json!("0".repeat(64))),
            ("/proof/pocket_floor_reference/preview_id", json!("another")),
            ("/native/floor_z_mm", json!(-4.7499)),
            ("/result/removed_mm3", json!(342.0002)),
            ("/index/faces/7/description/area_mm2", json!(400.)),
            ("/index/faces/7/description/bbox_mm/min/0", json!(27.001)),
            ("/index/faces/1", sample["index"]["faces"][7].clone()),
            ("/changes/0/regions/added", json!({})),
            ("/changes/0/regions/removed/bbox_mm/max/2", json!(-4.)),
            ("/changes/0/regions/removed/volume_mm3", json!(340.)),
        ] {
            let mut bad = sample.clone();
            *bad.pointer_mut(path).unwrap() = value;
            assert!(verify(&bad).is_err(), "{path}");
        }
        Ok(())
    }
}
