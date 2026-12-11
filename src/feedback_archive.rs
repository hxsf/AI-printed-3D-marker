//! A bounded archive of server-generated feedback members, never arbitrary paths.
use crate::{
    snapshot::hash,
    store::{Error, Result},
};
use flate2::bufread::GzDecoder;
use serde_json::Value;
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::{self, OpenOptions},
    io::{Read, Write},
    os::unix::fs::{DirBuilderExt, OpenOptionsExt},
    process::{Command, Stdio},
};

/// Includes ustar headers, member padding, and the two end-of-archive blocks.
pub(crate) const MAX_BYTES: usize = 8 * 1024 * 1024;

/// Verify the same immutable archive for Issue projection and discard safety.
/// Callers provide an already session-scoped receipt, never a client manifest.
pub(crate) fn verified_files(
    receipt: &Value,
    archive: &[u8],
) -> Result<(Value, BTreeMap<String, Vec<u8>>)> {
    let mismatch = || {
        Error::new(
            409,
            "feedback_archive_mismatch",
            "Frozen feedback failed its integrity check",
        )
    };
    if archive.len() > MAX_BYTES + 64 * 1024
        || receipt["archive"]["byte_length"].as_u64() != Some(archive.len() as u64)
        || receipt["archive"]["sha256"] != hash(archive)
    {
        return Err(mismatch());
    }
    let files = unpack(archive)?;
    let manifest: Value = serde_json::from_slice(files.get("manifest.json").ok_or_else(mismatch)?)
        .map_err(|_| mismatch())?;
    if manifest != receipt["manifest"]
        || manifest["schema"] != "workbench-feedback/v1"
        || manifest["id"] != receipt["id"]
        || manifest["scope"]["session_id"] != receipt["session_id"]
    {
        return Err(mismatch());
    }
    let descriptors = manifest["files"].as_array().ok_or_else(mismatch)?;
    let mut names = BTreeSet::new();
    for descriptor in descriptors {
        let name = descriptor["name"].as_str().ok_or_else(mismatch)?;
        let bytes = files.get(name).ok_or_else(mismatch)?;
        if name == "manifest.json"
            || !names.insert(name)
            || descriptor["byte_length"].as_u64() != Some(bytes.len() as u64)
            || descriptor["sha256"] != hash(bytes)
            || descriptor["media_type"]
                != if name.ends_with(".json") {
                    "application/json"
                } else {
                    "image/png"
                }
        {
            return Err(mismatch());
        }
    }
    if files.len() != names.len() + 1 {
        return Err(mismatch());
    }
    Ok((manifest, files))
}

fn unavailable() -> Error {
    Error::new(
        503,
        "feedback_archive_unavailable",
        "Cannot create the feedback archive with the local tar/gzip tools",
    )
}

fn allowed_name(name: &str) -> bool {
    if matches!(
        name,
        "manifest.json"
            | "feedback.json"
            | "user-body.json"
            | "version.json"
            | "actions.json"
            | "messages.json"
            | "events.json"
            | "process.json"
    ) {
        return true;
    }
    let Some(stem) = name.strip_prefix("evidence/").and_then(|tail| {
        tail.strip_suffix(".json")
            .or_else(|| tail.strip_suffix(".png"))
    }) else {
        return false;
    };
    stem.len() == 4 && stem != "0000" && stem.bytes().all(|byte| byte.is_ascii_digit())
}

fn validate(files: &[(String, Vec<u8>, String)]) -> Result<()> {
    let mut names = BTreeSet::new();
    let mut total = 1024usize;
    for (name, content, _) in files {
        if !allowed_name(name) || !names.insert(name.as_str()) {
            return Err(Error::invalid(
                "Feedback archive member name is invalid or duplicated",
            ));
        }
        let member = content
            .len()
            .div_ceil(512)
            .checked_mul(512)
            .and_then(|size| size.checked_add(512));
        total = member
            .and_then(|member| total.checked_add(member))
            .filter(|total| *total <= MAX_BYTES)
            .ok_or_else(|| {
                Error::invalid("Feedback archive exceeds the 8 MiB uncompressed limit")
            })?;
    }
    if !names.contains("manifest.json") {
        return Err(Error::invalid("Feedback archive requires manifest.json"));
    }
    Ok(())
}

pub(crate) fn pack(files: &[(String, Vec<u8>, String)]) -> Result<Vec<u8>> {
    validate(files)?;
    let directory = tempfile::Builder::new()
        .prefix("marker-feedback-")
        .tempdir()
        .map_err(|_| unavailable())?;
    if files
        .iter()
        .any(|(name, _, _)| name.starts_with("evidence/"))
    {
        fs::DirBuilder::new()
            .mode(0o700)
            .create(directory.path().join("evidence"))
            .map_err(|_| unavailable())?;
    }
    let mut members = files.iter().collect::<Vec<_>>();
    members.sort_by(|a, b| a.0.cmp(&b.0));
    for (name, bytes, _) in &members {
        let path = directory.path().join(name);
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&path)
            .map_err(|_| unavailable())?;
        file.write_all(bytes).map_err(|_| unavailable())?;
        let metadata = fs::symlink_metadata(&path).map_err(|_| unavailable())?;
        if !metadata.is_file() || metadata.file_type().is_symlink() {
            return Err(unavailable());
        }
    }
    // No shell, inherited environment, configurable executable, or caller path.
    // A blocking factor of one makes validate() account for every tar byte.
    let output = Command::new("/usr/bin/tar")
        .env_clear()
        .env("PATH", "/usr/bin:/bin")
        .env("LANG", "C")
        .env("LC_ALL", "C")
        .args([
            "--format=ustar",
            "--mtime=@0",
            "--owner=0",
            "--group=0",
            "--numeric-owner",
            "--mode=0600",
            "--blocking-factor=1",
            "--no-recursion",
            "-czf",
            "-",
            "-C",
        ])
        .arg(directory.path())
        .arg("--")
        .args(members.iter().map(|member| member.0.as_str()))
        .stdin(Stdio::null())
        .output()
        .map_err(|_| unavailable())?;
    if !output.status.success() || !output.stdout.starts_with(&[0x1f, 0x8b, 0x08]) {
        return Err(unavailable());
    }
    // Deflate framing may be slightly larger than incompressible input.
    if output.stdout.len() > MAX_BYTES + 64 * 1024 {
        return Err(unavailable());
    }
    Ok(output.stdout)
}

fn mismatch() -> Error {
    Error::new(
        409,
        "feedback_archive_mismatch",
        "Frozen feedback archive failed its integrity check",
    )
}

fn octal(field: &[u8], maximum: usize) -> Result<usize> {
    let start = field
        .iter()
        .position(|byte| !matches!(byte, b' ' | 0))
        .ok_or_else(mismatch)?;
    let end = field
        .iter()
        .rposition(|byte| !matches!(byte, b' ' | 0))
        .ok_or_else(mismatch)?
        + 1;
    field[start..end].iter().try_fold(0usize, |value, byte| {
        if !matches!(byte, b'0'..=b'7') {
            return Err(mismatch());
        }
        value
            .checked_mul(8)
            .and_then(|value| value.checked_add(usize::from(byte - b'0')))
            .filter(|value| *value <= maximum)
            .ok_or_else(mismatch)
    })
}

/// Read only this server's bounded GNU ustar/gzip format into memory. This is
/// not a general tar importer: no extraction, caller paths, or subprocesses.
pub(crate) fn unpack(archive: &[u8]) -> Result<BTreeMap<String, Vec<u8>>> {
    if archive.len() > MAX_BYTES + 64 * 1024 {
        return Err(mismatch());
    }
    // bufread consumes exactly one gzip member. Retained bytes reject both a
    // concatenated second stream and any other compressed trailing payload.
    let mut decoder = GzDecoder::new(archive);
    let mut decoded = Vec::new();
    decoder
        .by_ref()
        .take(MAX_BYTES as u64 + 1)
        .read_to_end(&mut decoded)
        .map_err(|_| mismatch())?;
    if decoded.len() > MAX_BYTES || !decoder.get_ref().is_empty() || decoded.len() % 512 != 0 {
        return Err(mismatch());
    }

    let mut files = BTreeMap::new();
    let mut offset = 0usize;
    while let Some(header) = decoded.get(offset..offset + 512) {
        if header.iter().all(|byte| *byte == 0) {
            if decoded.len() - offset < 1024
                || !decoded[offset..].iter().all(|byte| *byte == 0)
                || !files.contains_key("manifest.json")
            {
                return Err(mismatch());
            }
            return Ok(files);
        }
        let checksum = header.iter().enumerate().fold(0usize, |sum, (i, byte)| {
            sum + if (148..156).contains(&i) {
                usize::from(b' ')
            } else {
                usize::from(*byte)
            }
        });
        if octal(&header[148..156], 512 * 255)? != checksum
            || &header[257..263] != b"ustar\0"
            || &header[263..265] != b"00"
            || !matches!(header[156], b'0' | 0)
            || header[157..257].iter().any(|byte| *byte != 0)
            || header[345..512].iter().any(|byte| *byte != 0)
        {
            return Err(mismatch());
        }
        let name_end = header[..100]
            .iter()
            .position(|byte| *byte == 0)
            .unwrap_or(100);
        if header[name_end..100].iter().any(|byte| *byte != 0) {
            return Err(mismatch());
        }
        let name = std::str::from_utf8(&header[..name_end]).map_err(|_| mismatch())?;
        if !allowed_name(name) || files.contains_key(name) {
            return Err(mismatch());
        }
        let size = octal(&header[124..136], MAX_BYTES)?;
        let start = offset.checked_add(512).ok_or_else(mismatch)?;
        let end = start.checked_add(size).ok_or_else(mismatch)?;
        let next = start
            .checked_add(size.div_ceil(512).checked_mul(512).ok_or_else(mismatch)?)
            .ok_or_else(mismatch)?;
        let bytes = decoded.get(start..end).ok_or_else(mismatch)?;
        if decoded
            .get(end..next)
            .ok_or_else(mismatch)?
            .iter()
            .any(|byte| *byte != 0)
        {
            return Err(mismatch());
        }
        files.insert(name.to_owned(), bytes.to_vec());
        offset = next;
    }
    Err(mismatch())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn gzip_bytes(bytes: &[u8]) -> Vec<u8> {
        let mut encoder = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::fast());
        encoder.write_all(bytes).unwrap();
        encoder.finish().unwrap()
    }

    fn checksum(header: &mut [u8]) {
        header[148..156].fill(b' ');
        let value: usize = header.iter().map(|byte| usize::from(*byte)).sum();
        header[148..156].copy_from_slice(format!("{value:06o}\0 ").as_bytes());
    }

    fn tar_bytes(members: &[(&str, &[u8])]) -> Vec<u8> {
        let mut tar = Vec::new();
        for (name, bytes) in members {
            let mut header = [0u8; 512];
            header[..name.len()].copy_from_slice(name.as_bytes());
            header[124..136].copy_from_slice(format!("{:011o}\0", bytes.len()).as_bytes());
            header[156] = b'0';
            header[257..263].copy_from_slice(b"ustar\0");
            header[263..265].copy_from_slice(b"00");
            checksum(&mut header);
            tar.extend_from_slice(&header);
            tar.extend_from_slice(bytes);
            tar.resize(tar.len().div_ceil(512) * 512, 0);
        }
        tar.resize(tar.len() + 1024, 0);
        tar
    }

    fn assert_mismatch(archive: &[u8]) {
        let error = unpack(archive).unwrap_err();
        assert_eq!(error.status, 409);
        assert_eq!(error.code, "feedback_archive_mismatch");
    }

    fn json_file(name: &str, bytes: &[u8]) -> (String, Vec<u8>, String) {
        (name.into(), bytes.to_vec(), "application/json".into())
    }

    #[test]
    fn rejects_paths_duplicates_and_missing_manifest() {
        for name in [
            "../manifest.json",
            "/tmp/manifest.json",
            "evidence/../x.json",
            "evidence/0001.svg",
            "evidence/0000.json",
            "evidence/00001.json",
            "--checkpoint-action=exec=x",
            "source/model.py",
        ] {
            assert!(
                validate(&[json_file("manifest.json", b"{}"), json_file(name, b"{}")]).is_err()
            );
        }
        assert!(
            validate(&[
                json_file("manifest.json", b"{}"),
                json_file("manifest.json", b"{}")
            ])
            .is_err()
        );
        assert!(validate(&[json_file("feedback.json", b"{}")]).is_err());
    }

    #[test]
    fn counts_tar_overhead_against_the_limit() {
        let largest = MAX_BYTES - 1024 - 512;
        assert!(validate(&[json_file("manifest.json", &vec![b' '; largest])]).is_ok());
        assert!(validate(&[json_file("manifest.json", &vec![b' '; largest + 1])]).is_err());
    }

    #[test]
    fn deterministic_gzip_has_only_regular_fixed_members() {
        let files = vec![
            json_file("manifest.json", b"{}"),
            json_file("evidence/0001.json", br#"{"kind":"text"}"#),
        ];
        let packed = pack(&files).unwrap();
        let mut reversed = files.clone();
        reversed.reverse();
        assert_eq!(packed, pack(&reversed).unwrap());
        let mut decoder = Command::new("/usr/bin/gzip")
            .env_clear()
            .env("PATH", "/usr/bin:/bin")
            .args(["-dc"])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        decoder.stdin.take().unwrap().write_all(&packed).unwrap();
        let decoded = decoder.wait_with_output().unwrap();
        assert!(decoded.status.success());
        assert_eq!(decoded.stdout.len(), 3072);
        let first = &decoded.stdout[..512];
        let second = &decoded.stdout[1024..1536];
        assert!(first.starts_with(b"evidence/0001.json\0"));
        assert!(second.starts_with(b"manifest.json\0"));
        for header in [first, second] {
            assert_eq!(header[156], b'0');
            assert_eq!(&header[157..257], &[0; 100]);
            assert_eq!(&header[257..263], b"ustar\0");
        }
        assert!(decoded.stdout[2048..].iter().all(|byte| *byte == 0));
    }

    #[test]
    fn unpack_roundtrips_server_members() {
        let files = vec![
            json_file("manifest.json", b"{}"),
            json_file("user-body.json", b"{}"),
            json_file("evidence/0001.json", br#"{"kind":"image"}"#),
            (
                "evidence/0001.png".into(),
                vec![0, 255, 1],
                "image/png".into(),
            ),
        ];
        let expected: BTreeMap<_, _> = files
            .iter()
            .map(|(name, bytes, _)| (name.clone(), bytes.clone()))
            .collect();
        assert_eq!(unpack(&pack(&files).unwrap()).unwrap(), expected);
        let mut tar = tar_bytes(&[("manifest.json", b"{}")]);
        tar[156] = 0;
        checksum(&mut tar[..512]);
        tar.resize(tar.len() + 512, 0);
        assert_eq!(unpack(&gzip_bytes(&tar)).unwrap()["manifest.json"], b"{}");
    }

    #[test]
    fn unpack_rejects_broken_gzip_and_trailing_streams() {
        let valid = gzip_bytes(&tar_bytes(&[("manifest.json", b"{}")]));
        for bytes in [&[][..], b"not gzip", &valid[..valid.len() - 1]] {
            assert_mismatch(bytes);
        }
        let mut corrupt = valid.clone();
        let crc = corrupt.len() - 8;
        corrupt[crc] ^= 1;
        assert_mismatch(&corrupt);
        let mut trailing = valid.clone();
        trailing.push(0);
        assert_mismatch(&trailing);
        let mut concatenated = valid.clone();
        concatenated.extend_from_slice(&valid);
        assert_mismatch(&concatenated);
    }

    #[test]
    fn unpack_bounds_compressed_and_inflated_bytes() {
        assert_mismatch(&vec![0; MAX_BYTES + 64 * 1024 + 1]);
        assert_mismatch(&gzip_bytes(&vec![0; MAX_BYTES + 1]));
        let largest = vec![b'x'; MAX_BYTES - 512 - 1024];
        let tar = tar_bytes(&[("manifest.json", &largest)]);
        assert_eq!(tar.len(), MAX_BYTES);
        assert_eq!(unpack(&gzip_bytes(&tar)).unwrap()["manifest.json"], largest);
    }

    #[test]
    fn unpack_rejects_unsafe_names_types_and_headers() {
        for members in [
            vec![("../manifest.json", &b"{}"[..])],
            vec![("/manifest.json", &b"{}"[..])],
            vec![("evidence/../x.json", &b"{}"[..])],
            vec![("evidence/0001.svg", &b"{}"[..])],
            vec![("feedback.json", &b"{}"[..])],
            vec![("manifest.json", &b"{}"[..]), ("manifest.json", &b"{}"[..])],
        ] {
            assert_mismatch(&gzip_bytes(&tar_bytes(&members)));
        }
        let valid = tar_bytes(&[("manifest.json", b"{}")]);
        let mut bad_checksum = valid.clone();
        bad_checksum[0] ^= 1;
        assert_mismatch(&gzip_bytes(&bad_checksum));
        for (position, value) in [
            (257, b'x'), // ustar magic
            (263, b'1'), // ustar version
            (156, b'2'), // symlink
            (156, b'1'), // hard link
            (156, b'5'), // directory
            (156, b'x'), // extended header
            (345, b'x'), // prefix
            (157, b'x'), // link destination on a regular file
            (20, b'x'),  // hidden bytes after name terminator
            (124, b'9'), // non-octal size
            (124, 128),  // base-256 size
        ] {
            let mut bad = valid.clone();
            bad[position] = value;
            checksum(&mut bad[..512]);
            assert_mismatch(&gzip_bytes(&bad));
        }
        let mut oversized = valid;
        oversized[124..136].copy_from_slice(format!("{:011o}\0", MAX_BYTES + 1).as_bytes());
        checksum(&mut oversized[..512]);
        assert_mismatch(&gzip_bytes(&oversized));
    }

    #[test]
    fn unpack_rejects_truncated_members_padding_and_terminators() {
        let valid = tar_bytes(&[("manifest.json", b"{}")]);
        for length in [0, 511, 512, 513, 1024, valid.len() - 512, valid.len() - 1] {
            assert_mismatch(&gzip_bytes(&valid[..length]));
        }
        let mut padding = valid.clone();
        padding[514] = 1;
        assert_mismatch(&gzip_bytes(&padding));
        let mut trailing = valid.clone();
        trailing.resize(trailing.len() + 512, 0);
        *trailing.last_mut().unwrap() = 1;
        assert_mismatch(&gzip_bytes(&trailing));
        let mut missing_body = valid;
        missing_body[124..136].copy_from_slice(format!("{:011o}\0", 4096).as_bytes());
        checksum(&mut missing_body[..512]);
        assert_mismatch(&gzip_bytes(&missing_body));
    }
}
