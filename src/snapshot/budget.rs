//! Decoded snapshot budgets. The runner may report an oversize output without
//! transmitting it. Only the API can decide whether a full snapshot is valid.
use super::{Error, Result, SnapshotInput, invalid, safe_name};
use serde::{Deserialize, Serialize};
use std::{collections::BTreeMap, sync::LazyLock};

#[derive(Deserialize, Serialize)]
pub(crate) struct Limits {
    file_count: usize,
    total_bytes: usize,
    artifact_bytes: usize,
    source_bytes: usize,
    pub(super) frozen_fcstd_bytes: usize,
    file_bytes: BTreeMap<String, usize>,
}

pub(crate) static LIMITS: LazyLock<Limits> = LazyLock::new(|| {
    serde_json::from_str(include_str!(
        "../../cad_samples/source_runner/snapshot_limits.json"
    ))
    .expect("installed CAD snapshot limits")
});

fn cap(name: &str, frozen_fcstd: bool) -> usize {
    if name.starts_with("source/") {
        LIMITS.source_bytes
    } else if frozen_fcstd && matches!(name, "origin.FCStd" | "model.FCStd") {
        LIMITS.frozen_fcstd_bytes
    } else {
        LIMITS
            .file_bytes
            .get(name)
            .copied()
            .unwrap_or(LIMITS.artifact_bytes)
    }
}

// Only exporter-owned names may appear in user feedback. Never echo a runner
// path, project label or exception text as a diagnostic.
fn label(name: &str) -> (&str, &'static str, &'static str) {
    let split = "可将独立工件拆开建模，或确认哪些细节可以简化。";
    let diff = "可分次修改不同工件，减少单次差异。";
    match name {
        "model.stl" => (
            name,
            "制造网格",
            "未降低制造精度。请拆分独立工件，或指定允许简化的细节。",
        ),
        "model.glb" => (
            name,
            "显示网格",
            "可拆分独立工件，或减少非必要的曲面和边线。",
        ),
        "geometry-index.json" => (name, "几何选区索引", split),
        "model.FCStd" | "origin.FCStd" => (name, "FreeCAD 文档", split),
        "model.brep" | "model.step" => (name, "实体几何", split),
        "manifest.json" | "source/inventory.json" => (name, "文件清单", split),
        "source/model.py" => (name, "模型源码", "请精简源码后重试。"),
        "diff/diff.json" => (name, "差异清单", diff),
        _ => {
            let mut path = name.strip_prefix("diff/").unwrap_or("");
            if let Some(rest) = path.strip_prefix("solid-difference-")
                && let Some((n, tail)) = rest.split_once('/')
                && matches!(n.as_bytes(), [b'1'..=b'8'])
            {
                path = tail;
            }
            match path.split_once('/') {
                Some(("added" | "removed", "model.stl")) => (name, "差异网格", diff),
                Some(("added" | "removed", "model.glb")) => (name, "差异显示网格", diff),
                Some(("added" | "removed", "model.brep")) => (name, "差异实体", diff),
                _ => ("其他文件", "CAD 产物", split),
            }
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Usage {
    snapshot_file: String,
    actual_bytes: usize,
    total_bytes: usize,
    file_count: usize,
    frozen_fcstd: bool,
}

impl Usage {
    fn error(self) -> Option<Error> {
        let max = cap(&self.snapshot_file, self.frozen_fcstd);
        let size = self.actual_bytes;
        let (name, role, hint) = label(&self.snapshot_file);
        let mut detail = String::new();
        if self.file_count > LIMITS.file_count {
            detail.push_str(&format!(
                "共 {} 个文件，上限 {} 个。",
                self.file_count, LIMITS.file_count
            ));
        }
        if size > max {
            detail.push_str(&format!(
                "{name}（{role}）占 {size} 字节，单文件上限 {max} 字节。"
            ));
        }
        if self.total_bytes > LIMITS.total_bytes {
            detail.push_str(&format!(
                "已计入 {} 字节，整版上限 {} 字节。",
                self.total_bytes, LIMITS.total_bytes
            ));
            if size <= max {
                detail.push_str(&format!("其中最大文件 {name}（{role}）占 {size} 字节。"));
            }
        }
        (!detail.is_empty()).then(|| {
            Error::new(
                422,
                "snapshot_limit",
                format!("本次 CAD 产物超限，未归档该稿。{detail}{hint}"),
            )
        })
    }
}

pub(crate) fn runner_error(bytes: &[u8]) -> Option<Error> {
    // The longest valid path is 200 ASCII bytes. The frame contains only
    // this name, three byte/count observations and the document profile.
    if bytes.len() > 512 {
        return None;
    }
    let report: Usage = serde_json::from_slice(bytes).ok()?;
    safe_name(&report.snapshot_file).ok()?;
    if report.file_count == 0 || report.actual_bytes > report.total_bytes {
        return None;
    }
    report.error()
}

pub(super) fn check(input: &SnapshotInput, frozen_fcstd: bool) -> Result<()> {
    let mut usage = Usage {
        snapshot_file: String::new(),
        actual_bytes: 0,
        total_bytes: 0,
        file_count: input.artifacts.len() + input.source_files.len() + 1,
        frozen_fcstd,
    };
    if usage.file_count > LIMITS.file_count {
        return Err(usage.error().expect("file count exceeded"));
    }
    let mut priority = (false, 0);
    let mut observe = |name: &str, value: &str| -> Result<()> {
        // STANDARD requires padded, four-byte groups. Decoding below still
        // validates every byte, padding and trailing bits before any archive.
        if !value.len().is_multiple_of(4) {
            return Err(invalid("Invalid snapshot base64"));
        }
        let size = value.len() / 4 * 3
            - usize::from(value.ends_with('='))
            - usize::from(value.ends_with("=="));
        usage.total_bytes = usage
            .total_bytes
            .checked_add(size)
            .ok_or_else(|| invalid("Snapshot size overflow"))?;
        let rank = (size > cap(name, frozen_fcstd), size);
        if rank > priority {
            priority = rank;
            usage.snapshot_file = name.to_owned();
            usage.actual_bytes = size;
        }
        Ok(())
    };
    observe("manifest.json", &input.manifest_base64)?;
    for (name, value) in &input.artifacts {
        safe_name(name)?;
        observe(name, value)?;
    }
    for (name, value) in &input.source_files {
        safe_name(name)?;
        observe(&format!("source/{name}"), value)?;
    }
    match usage.error() {
        Some(error) => Err(error),
        None => Ok(()),
    }
}
