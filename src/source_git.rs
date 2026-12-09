//! API-owned, local-only Git objects for validated source. SQLite owns visibility.
use crate::{
    snapshot::{hash, verify_source_inventory},
    store::{Error, Result, Store},
};
use rusqlite::{Connection, OptionalExtension};
use serde::Serialize;
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    env,
    fs::{self, File},
    io::Write,
    os::unix::fs::DirBuilderExt,
    path::{Path, PathBuf},
    process::{Command, Stdio},
};
use uuid::Uuid;

pub(crate) fn source_commit(conn: &Connection, preview: &str) -> Result<Option<String>> {
    Ok(conn
        .query_row(
            "SELECT commit_id FROM preview_source_commits WHERE preview_id=?1",
            [preview],
            |r| r.get(0),
        )
        .optional()?)
}

fn git_error(detail: impl std::fmt::Display) -> Error {
    eprintln!("CAD source Git: {detail}");
    Error::new(
        503,
        "source_git_unavailable",
        "The local CAD source repository is unavailable",
    )
}

pub(crate) fn archived_sources(
    conn: &Connection,
    preview: &str,
    declared: &Value,
) -> Result<BTreeMap<String, Vec<u8>>> {
    let mut stmt = conn.prepare("SELECT name,content,sha256 FROM snapshot_artifacts WHERE preview_id=?1 AND name GLOB 'source/*'")?;
    let mut files = BTreeMap::new();
    let mut rows = stmt.query([preview])?;
    while let Some(row) = rows.next()? {
        let name: String = row.get(0)?;
        let bytes: Vec<u8> = row.get(1)?;
        let digest: String = row.get(2)?;
        if hash(&bytes) != digest {
            return Err(git_error(format!(
                "Archived {name} differs from its SHA-256"
            )));
        }
        files.insert(name["source/".len()..].to_owned(), bytes);
    }
    verify_source_inventory(&files, declared).map_err(|error| git_error(error.message))?;
    Ok(files)
}

struct SourceTree {
    uid: String,
    repository_uid: String,
    parent: Option<String>,
    files: BTreeMap<String, Vec<u8>>,
}

fn source_tree(conn: &Connection, preview: &str) -> Result<SourceTree> {
    let (session, uid, repository_uid, base, parameters, digest, manifest): (String, String, String, Option<String>, String, String, Vec<u8>) = conn.query_row(
        "SELECT p.session_id,s.model_uid,COALESCE(branch.repository_uid,s.model_uid),p.base_preview_id,p.parameters,b.manifest_sha256,a.content
         FROM previews p JOIN sessions s ON s.id=p.session_id
         LEFT JOIN source_branches branch ON branch.session_id=s.id
         JOIN preview_snapshots b ON b.preview_id=p.id
         JOIN snapshot_artifacts a ON a.preview_id=p.id AND a.name='manifest.json' WHERE p.id=?1",
        [preview], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?, r.get(5)?, r.get(6)?)),
    ).optional()?.ok_or_else(Error::missing)?;
    if hash(&manifest) != digest {
        return Err(git_error("CAD manifest does not match the frozen SHA-256"));
    }
    let manifest: Value = serde_json::from_slice(&manifest).map_err(git_error)?;
    let declared = &manifest["source"]["sha256"];
    let source = archived_sources(conn, preview, declared)?;
    let mut files = BTreeMap::new();
    for (name, bytes) in source {
        // Preserve executable source as data and a small set of reproducibility metadata.
        if name == "inventory.json" || name == "requirements.txt" || name.ends_with(".py") {
            if !name.split('/').all(|part| !part.starts_with('.'))
                || std::str::from_utf8(&bytes).is_err()
            {
                return Err(Error::invalid(
                    "Git source must be UTF-8 with visible, relative paths",
                ));
            }
            files.insert(format!("source/{name}"), bytes);
        }
    }
    files.insert("parameters.json".to_owned(), parameters.into_bytes());
    files.insert(
        "reproduction.json".to_owned(),
        serde_json::to_vec(&json!({
            "schema": "marker-cad-source/v1", "session_id": session, "model_uid": uid,
            "preview_id": preview, "base_preview_id": base,
            "manifest_sha256": digest, "source_bundle_sha256": declared,
        }))?,
    );
    let branch_parent = conn
        .query_row(
            "SELECT parent_preview_id FROM source_branch_preview_parents WHERE preview_id=?1",
            [preview],
            |row| row.get::<_, String>(0),
        )
        .optional()?;
    let parent = match branch_parent.or(base) {
        Some(base) => source_commit(conn, &base)?,
        None => None,
    };
    Ok(SourceTree {
        uid,
        repository_uid,
        parent,
        files,
    })
}

fn valid_oid(value: &str) -> bool {
    value.len() == 40
        && value
            .bytes()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
}

struct Repository(PathBuf);

impl Repository {
    fn at(root: &Path, uid: &str) -> Result<Self> {
        if !Uuid::parse_str(uid).is_ok_and(|id| id.to_string() == uid) {
            return Err(git_error("Invalid local model UID"));
        }
        Ok(Self(root.join("model-sources").join(format!("{uid}.git"))))
    }

    fn init(&self) -> Result<()> {
        let parent = self.0.parent().unwrap();
        fs::DirBuilder::new()
            .mode(0o700)
            .recursive(true)
            .create(parent)
            .map_err(git_error)?;
        match fs::symlink_metadata(&self.0) {
            Ok(metadata) if metadata.is_dir() => return Ok(()),
            Ok(_) => return Err(git_error("Model repository path is not a directory")),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => (),
            Err(error) => return Err(git_error(error)),
        }
        let staged = tempfile::Builder::new()
            .prefix(".init-")
            .tempdir_in(parent)
            .map_err(git_error)?;
        Self(staged.path().to_owned()).run(
            &[
                "init",
                "--bare",
                "--quiet",
                "--template=",
                "--object-format=sha1",
            ],
            None,
            None,
        )?;
        fs::rename(staged.path(), &self.0).map_err(git_error)?;
        File::open(parent)
            .and_then(|dir| dir.sync_all())
            .map_err(git_error)?;
        File::open(parent.parent().unwrap())
            .and_then(|dir| dir.sync_all())
            .map_err(git_error)?;
        Ok(())
    }

    fn run(&self, args: &[&str], input: Option<&[u8]>, index: Option<&Path>) -> Result<Vec<u8>> {
        let mut command = Command::new("git");
        command
            .env_clear()
            .env(
                "PATH",
                env::var_os("PATH").unwrap_or_else(|| "/usr/bin:/bin".into()),
            )
            .env("LC_ALL", "C")
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .env("GIT_CONFIG_GLOBAL", "/dev/null")
            .env("GIT_NO_REPLACE_OBJECTS", "1")
            .env("GIT_TERMINAL_PROMPT", "0")
            .env("GIT_AUTHOR_NAME", "Marker CAD")
            .env("GIT_AUTHOR_EMAIL", "marker@localhost")
            .env("GIT_COMMITTER_NAME", "Marker CAD")
            .env("GIT_COMMITTER_EMAIL", "marker@localhost")
            .args([
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "protocol.allow=never",
                "-c",
                "commit.gpgSign=false",
                "-c",
                "core.fsync=all",
                "-c",
                "core.fsyncMethod=fsync",
                "-c",
                "maintenance.auto=false",
            ])
            .arg("--git-dir")
            .arg(&self.0)
            .args(args)
            .stdin(if input.is_some() {
                Stdio::piped()
            } else {
                Stdio::null()
            })
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        if let Some(path) = index {
            command.env("GIT_INDEX_FILE", path);
        }
        let mut child = command.spawn().map_err(git_error)?;
        let written = input.map(|bytes| child.stdin.take().unwrap().write_all(bytes));
        let output = child.wait_with_output().map_err(git_error)?;
        if !output.status.success() {
            return Err(git_error(format!(
                "git {}: {}",
                args[0],
                String::from_utf8_lossy(&output.stderr)
            )));
        }
        if let Some(result) = written {
            result.map_err(git_error)?;
        }
        Ok(output.stdout)
    }

    fn oid(&self, args: &[&str], input: Option<&[u8]>, index: Option<&Path>) -> Result<String> {
        let result = String::from_utf8(self.run(args, input, index)?).map_err(git_error)?;
        let oid = result.trim_end();
        if !valid_oid(oid) {
            return Err(git_error("Git did not return a full object ID"));
        }
        Ok(oid.to_owned())
    }

    fn pin_name(preview: &str) -> String {
        format!("refs/marker/previews/{preview}")
    }

    fn write_commit(&self, preview: &str, source: &SourceTree) -> Result<String> {
        let index_dir = tempfile::tempdir_in(&self.0).map_err(git_error)?;
        let index = index_dir.path().join("index");
        let mut records = Vec::new();
        for (name, bytes) in &source.files {
            let oid = self.oid(
                &["hash-object", "-w", "--no-filters", "--stdin"],
                Some(bytes),
                None,
            )?;
            records.extend_from_slice(format!("100644 {oid}\t{name}\0").as_bytes());
        }
        self.run(
            &["update-index", "-z", "--index-info"],
            Some(&records),
            Some(&index),
        )?;
        let tree = self.oid(&["write-tree"], None, Some(&index))?;
        let mut args = vec!["commit-tree", &tree, "-m", "Archive verified CAD source"];
        if let Some(parent) = &source.parent {
            if !valid_oid(parent) {
                return Err(git_error("Invalid parent commit"));
            }
            args.extend(["-p", parent]);
        }
        let oid = self.oid(&args, None, None)?;
        self.run(
            &[
                "update-ref",
                &Self::pin_name(preview),
                &oid,
                "0000000000000000000000000000000000000000",
            ],
            None,
            None,
        )?;
        Ok(oid)
    }

    fn verify(&self, preview: &str, oid: &str, source: &SourceTree) -> Result<()> {
        if !valid_oid(oid)
            || self.oid(
                &[
                    "rev-parse",
                    "--verify",
                    &format!("{}^{{commit}}", Self::pin_name(preview)),
                ],
                None,
                None,
            )? != oid
        {
            return Err(git_error("The frozen preview and its Git pin differ"));
        }
        let lineage = self.run(&["rev-list", "--parents", "-1", oid], None, None)?;
        let expected = source
            .parent
            .as_ref()
            .map_or_else(|| format!("{oid}\n"), |parent| format!("{oid} {parent}\n"));
        if lineage != expected.as_bytes() {
            return Err(git_error(
                "The Git parent differs from the frozen base preview",
            ));
        }
        let entries = self.run(&["ls-tree", "-rz", "--full-tree", oid], None, None)?;
        let entries = std::str::from_utf8(&entries).map_err(git_error)?;
        let mut count = 0;
        for entry in entries.split_terminator('\0') {
            let (mode, name) = entry
                .split_once('\t')
                .ok_or_else(|| git_error("Invalid Git tree entry"))?;
            let blob = mode
                .strip_prefix("100644 blob ")
                .filter(|blob| valid_oid(blob))
                .ok_or_else(|| git_error("Invalid Git source blob"))?;
            let bytes = source
                .files
                .get(name)
                .ok_or_else(|| git_error("Unrecognized Git source file"))?;
            if self.run(&["cat-file", "blob", blob], None, None)? != *bytes {
                return Err(git_error(format!(
                    "Git source differs from frozen bytes: {name}"
                )));
            }
            count += 1;
        }
        if count != source.files.len() {
            return Err(git_error("Git source file set differs from frozen source"));
        }
        Ok(())
    }
}

pub(crate) fn archive(root: &Path, conn: &Connection, preview: &str) -> Result<String> {
    let source = source_tree(conn, preview)?;
    let repo = Repository::at(root, &source.repository_uid)?;
    repo.init()?;
    repo.write_commit(preview, &source)
}

pub(crate) fn branch_ref(session: &str) -> String {
    format!("refs/heads/marker/{session}")
}

pub(crate) fn project_branch(
    root: &Path,
    repository: &str,
    session: &str,
    synced: Option<&str>,
    desired: &str,
) -> Result<()> {
    if !Uuid::parse_str(session).is_ok_and(|id| id.to_string() == session)
        || !valid_oid(desired)
        || synced.is_some_and(|oid| !valid_oid(oid))
    {
        return Err(git_error("Invalid local branch identity"));
    }
    let repo = Repository::at(root, repository)?;
    let name = branch_ref(session);
    let listing = repo.run(
        &[
            "for-each-ref",
            "--format=%(refname) %(objectname) %(symref)",
            &name,
        ],
        None,
        None,
    )?;
    let listing = std::str::from_utf8(&listing).map_err(git_error)?;
    let mut actual = None;
    for line in listing.lines() {
        if let Some((reference, contents)) = line.split_once(' ')
            && reference == name
        {
            let (oid, symbolic) = contents
                .split_once(' ')
                .ok_or_else(|| git_error("Invalid Git branch ref"))?;
            if !symbolic.is_empty() || !valid_oid(oid) {
                return Err(git_error("Expected a direct Git branch ref"));
            }
            actual = Some(oid);
        }
    }
    if actual == Some(desired) {
        return Ok(());
    }
    if actual != synced {
        return Err(Error::new(
            409,
            "source_branch_conflict",
            "The local Git branch differs from the API's recorded head",
        ));
    }
    repo.run(
        &[
            "update-ref",
            "--no-deref",
            &name,
            desired,
            synced.unwrap_or("0000000000000000000000000000000000000000"),
        ],
        None,
        None,
    )?;
    Ok(())
}

#[derive(Serialize)]
struct SourceFile {
    name: String,
    sha256: String,
    byte_length: usize,
}

#[derive(Serialize)]
pub(crate) struct SourceVersion {
    pub(crate) source_commit_id: String,
    model_uid: String,
    parent_commit_id: Option<String>,
    files: Vec<SourceFile>,
}

pub(crate) fn verified_source(
    root: &Path,
    conn: &Connection,
    preview: &str,
) -> Result<Option<SourceVersion>> {
    let Some(commit) = source_commit(conn, preview)? else {
        return Ok(None);
    };
    let source = source_tree(conn, preview)?;
    let repo = Repository::at(root, &source.repository_uid)?;
    repo.verify(preview, &commit, &source)?;
    Ok(Some(SourceVersion {
        source_commit_id: commit,
        model_uid: source.uid,
        parent_commit_id: source.parent,
        files: source
            .files
            .into_iter()
            .map(|(name, bytes)| SourceFile {
                name,
                sha256: hash(&bytes),
                byte_length: bytes.len(),
            })
            .collect(),
    }))
}

impl Store {
    pub(crate) fn preview_source(&self, preview: &str) -> Result<Value> {
        let conn = self.connection()?;
        let exists = conn
            .query_row("SELECT 1 FROM previews WHERE id=?1", [preview], |_| Ok(()))
            .optional()?;
        if exists.is_none() {
            return Err(Error::missing());
        }
        let source = verified_source(self.root(), &conn, preview)?;
        Ok(json!({ "preview_id": preview, "source": source }))
    }
}
