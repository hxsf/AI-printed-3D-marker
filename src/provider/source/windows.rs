//! Positions and quotes always refer to the host's frozen UTF-8 bytes.
//! No search string or source content is persisted by an ask.
use super::{INVALID, ManagedRoot, Project, RESTART, SourceEdit, read_excerpt};
use crate::source_project::ENTRYPOINT;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

const WINDOW: usize = 4096;
// Account for the actual serialized excerpts, including all their metadata.
// This bounds many tiny windows as well as a few long ones.
const VISIBLE_BYTES: usize = 16 * 1024;

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Read {
    path: Option<String>,
    first_line: usize,
    last_line: usize,
    #[serde(default)]
    find: String,
    #[serde(default)]
    start_byte: usize,
}

fn error(code: &str, retry: &str) -> Value {
    json!({"tool":"read_source","ok":false,"code":code,"retry":retry})
}

impl Read {
    pub(super) fn select(&self, project: &Project) -> Value {
        let path = self
            .path
            .as_deref()
            .or_else(|| (project.files.len() == 1).then_some(ENTRYPOINT));
        let Some((path, file)) = path.and_then(|p| project.files.get_key_value(p)) else {
            return error(
                "unknown_file",
                "Use a path in files. Omit path for a single file.",
            );
        };
        let window = if project.native_parameters.is_some() && path == ENTRYPOINT {
            native_window(
                file,
                self.first_line,
                self.last_line,
                &self.find,
                self.start_byte,
            )
        } else if self.find.is_empty() && self.start_byte == 0 {
            read_excerpt(file, self.first_line, self.last_line)
                .map(|(lines, end)| {
                    Some(json!({"first_line":self.first_line,"last_line":end,"lines":lines}))
                })
                .map_err(|_| INVALID)
        } else {
            Err(INVALID)
        };
        match window {
            Err(_) => error(
                "invalid_range",
                "Use 1-64 lines or a short literal. Start at 0 or use next_byte.",
            ),
            Ok(None) => error(
                "not_found",
                "Change the literal or line range. Reset start_byte to 0.",
            ),
            Ok(Some(mut read)) => {
                read["path"] = json!(path);
                decorate(project, &mut read);
                read
            }
        }
    }
}

fn decorate(project: &Project, read: &mut Value) {
    read["tool"] = json!("read_source");
    read["ok"] = json!(true);
    let lines = read["lines"].take();
    project.add_lengths(read, lines.as_str().unwrap());
    read["lines"] = lines;
}

// Cursor and range endpoints are absolute byte offsets. Keep CRLF intact in
// interior lines and never split a code point. A search can revisit the same
// line: the next cursor points at the next literal, even when matches overlap.
pub(super) fn native_window(
    file: &str,
    first: usize,
    last: usize,
    find: &str,
    cursor: usize,
) -> Result<Option<Value>, &'static str> {
    if first == 0
        || last < first
        || find.len() > 96
        || find.contains(['\r', '\n'])
        || (find.is_empty() && last - first >= 64)
        || !file.is_char_boundary(cursor)
    {
        return Err(INVALID);
    }
    let mut starts = vec![0];
    starts.extend(
        file.match_indices('\n')
            .map(|(i, _)| i + 1)
            .filter(|&i| i < file.len()),
    );
    let line_end = |n: usize| {
        starts
            .get(n)
            .map_or_else(|| file.strip_suffix('\n').unwrap_or(file).len(), |i| i - 1)
    };
    let last = last.min(starts.len());
    if file.is_empty() || first > last {
        return Ok(None);
    }
    let pos = starts[first - 1].max(cursor);
    let stop = line_end(last);
    if pos > stop {
        return Ok(None);
    }
    let mut read = json!({});
    let (start, end) = if find.is_empty() {
        let end = file.floor_char_boundary(stop.min(pos + WINDOW));
        if end < stop {
            read["next_byte"] = json!(end);
        }
        (pos, end)
    } else {
        let Some(found) = file[pos..stop].find(find) else {
            return Ok(None);
        };
        let hit = pos + found;
        let line = starts.partition_point(|&i| i <= hit);
        read["match_line"] = json!(line);
        read["match_byte"] = json!(hit);
        let after = hit + find.chars().next().unwrap().len_utf8();
        if let Some(next) = file[after..stop].find(find) {
            read["next_byte"] = json!(after + next);
        }
        let mut start = starts[line - 1];
        let mut end = line_end(line);
        if end - start > WINDOW {
            // Center the hit where possible, including both sides for a unique quote.
            start = file
                .ceil_char_boundary(start.max((end - WINDOW).min(hit.saturating_sub(WINDOW / 2))));
            end = file.floor_char_boundary(end.min(start + WINDOW));
        } else {
            for prev in (first.max(line.saturating_sub(4))..line).rev() {
                if end - starts[prev - 1] > WINDOW {
                    break;
                }
                start = starts[prev - 1];
            }
            for next in line + 1..=last.min(line + 8) {
                if line_end(next) - start > WINDOW {
                    break;
                }
                end = line_end(next);
            }
        }
        (start, end)
    };
    read["first_line"] = json!(starts.partition_point(|&n| n <= start));
    read["last_line"] = json!(starts.partition_point(|&n| n <= end));
    read["start_byte"] = json!(start);
    read["end_byte"] = json!(end);
    read["lines"] = json!(&file[start..end]);
    Ok(Some(read))
}

fn visible(input: &Value) -> impl DoubleEndedIterator<Item = &Value> {
    input["earlier_reads"]
        .as_array()
        .into_iter()
        .flatten()
        .chain(input.get("read"))
}

// Both sides of the Worker pipe retain the same receipts. A miss never calls
// this function. Separate windows never become a single synthetic quote.
pub(super) fn remember(input: &mut Value, read: Value) {
    let mut previous = vec![];
    if let (Some(start), Some(end)) = (read["start_byte"].as_u64(), read["end_byte"].as_u64()) {
        let cost = |r: &Value| serde_json::to_vec(r).unwrap().len() + 1;
        let mut remaining = VISIBLE_BYTES.saturating_sub(cost(&read));
        for old in visible(input).rev() {
            if old["path"] != read["path"] {
                break;
            }
            if old["start_byte"].as_u64().is_some_and(|i| i >= start)
                && old["end_byte"].as_u64().is_some_and(|i| i <= end)
            {
                continue;
            }
            let Some(left) = remaining.checked_sub(cost(old)) else {
                break;
            };
            remaining = left;
            previous.push(old.clone());
        }
    }
    input["read"] = read;
    if previous.is_empty() {
        input.as_object_mut().unwrap().remove("earlier_reads");
    } else {
        previous.reverse();
        input["earlier_reads"] = Value::Array(previous);
    }
}

pub(super) fn seed(input: &Value) -> Value {
    let mut cache = json!({});
    for key in ["read", "earlier_reads"] {
        if let Some(value) = input.get(key) {
            cache[key] = value.clone();
        }
    }
    cache
}

// Only the API's observed locations travel across ask. In particular, do not
// take a Worker-supplied snippet or a literal search as a future read grant.
pub(super) fn save(cache: &Value, resume: &mut Value) -> Result<(), &'static str> {
    let obj = resume.as_object_mut().ok_or(INVALID)?;
    obj.remove("read");
    obj.remove("earlier_reads");
    obj.remove("read_positions");
    let positions: Vec<_> = visible(cache)
        .map(|r| {
            let mut pos = json!({});
            for key in [
                "path",
                "first_line",
                "last_line",
                "start_byte",
                "end_byte",
                "match_byte",
                "next_byte",
            ] {
                if let Some(value) = r.get(key) {
                    pos[key] = value.clone();
                }
            }
            pos
        })
        .collect();
    if !positions.is_empty() {
        obj.insert("read_positions".into(), Value::Array(positions));
    }
    Ok(())
}

// The message/session/commit fence has already been checked by dialogue::open.
pub(super) fn restore(project: &Project, input: &mut Value) -> Result<(), &'static str> {
    let Some(saved) = input
        .as_object_mut()
        .ok_or(RESTART)?
        .remove("read_positions")
    else {
        return Ok(());
    };
    for point in saved.as_array().ok_or(RESTART)? {
        let path = point["path"].as_str().ok_or(RESTART)?;
        let file = project.files.get(path).ok_or(RESTART)?;
        let number = |k: &str| point[k].as_u64().map(|n| n as usize).ok_or(RESTART);
        let first = number("first_line")?;
        let last = number("last_line")?;
        let mut read = json!({"path":path,"first_line":first,"last_line":last});
        if project.native_parameters.is_some() && path == ENTRYPOINT {
            let start = number("start_byte")?;
            let end = number("end_byte")?;
            let lines = file.get(start..end).ok_or(RESTART)?;
            if lines.len() > WINDOW
                || first != 1 + file[..start].matches('\n').count()
                || last != first + lines.matches('\n').count()
                || last - first >= 64
                || last > file.lines().count()
            {
                return Err(RESTART);
            }
            read["start_byte"] = json!(start);
            read["end_byte"] = json!(end);
            for key in ["match_byte", "next_byte"] {
                if point.get(key).is_some() {
                    let pos = number(key)?;
                    if !file.is_char_boundary(pos) {
                        return Err(RESTART);
                    }
                    read[key] = json!(pos);
                }
            }
            if let Some(pos) = read["match_byte"].as_u64() {
                let pos = pos as usize;
                if !(start..end).contains(&pos) {
                    return Err(RESTART);
                }
                read["match_line"] = json!(1 + file[..pos].matches('\n').count());
            }
            read["lines"] = json!(lines);
        } else {
            let (lines, end) = read_excerpt(file, first, last).map_err(|_| RESTART)?;
            if end != last {
                return Err(RESTART);
            }
            read["lines"] = json!(lines);
        }
        decorate(project, &mut read);
        remember(input, read);
    }
    Ok(())
}

// Enforce the same read and size boundary on the Worker and on the API before
// accepting a build. apply() separately requires unique, disjoint matches.
pub(super) fn permits(input: &Value, project: &Project, edit: &SourceEdit) -> bool {
    let path = edit.path();
    if crate::source_edit::validate_source_path(path).is_err() {
        return false;
    }
    let Some(file) = project.files.get(path) else {
        return false;
    };
    let Ok(changes) = edit.fragments() else {
        return false;
    };
    if changes
        .iter()
        .map(|(a, b)| a.len() + b.len())
        .sum::<usize>()
        > ManagedRoot::MAX_FILE_BYTES
        || changes.iter().any(|(before, _)| {
            !visible(input).any(|read| {
                read["path"] == path
                    && read["lines"]
                        .as_str()
                        .is_some_and(|lines| lines.contains(*before))
            })
        })
    {
        return false;
    }
    edit.apply(Some(file)).is_ok_and(|draft| {
        !draft.contains('\0')
            && (project.native_parameters.is_none()
                || path != ENTRYPOINT
                || draft.len() <= ManagedRoot::MAX_FILE_BYTES)
    })
}

#[cfg(test)]
mod tests {
    use super::super::{Picks, Replacement, checked_patch};
    use super::*;
    use std::collections::BTreeMap;

    #[test]
    fn source_windows_page_resume_and_only_patch_exact_visible_quotes() {
        let file = format!("mark_x=1; # {} mark_y=2\r\n", "甲".repeat(3400))
            + "p2=2\np3=3\np4=4\np5=5\np6=6\n";
        let project = Project {
            files: BTreeMap::from([(ENTRYPOINT.into(), file)]),
            native_parameters: Some(json!({})),
            picks: Picks::from_geometry("", &Value::Null, &Value::Null, std::iter::empty(), vec![])
                .unwrap(),
            correction: None,
            revision: 1,
            identity: Value::Null,
        };
        let read = |line: usize, literal: &str, cursor: usize| {
            let query: Read = serde_json::from_value(json!({"first_line":line,"last_line":line,
                "find":literal,"start_byte":cursor}))
            .unwrap();
            query.select(&project)
        };
        let first = read(1, "mark_", 0);
        let next = first["next_byte"].as_u64().unwrap() as usize;
        let second = read(1, "mark_", next);
        assert!(first["lines"].as_str().unwrap().starts_with("mark_x=1"));
        assert_eq!(second["match_byte"], next);
        assert!(second["lines"].as_str().unwrap().ends_with("mark_y=2\r"));
        assert!(next > WINDOW);
        assert!(first["lines"].as_str().unwrap().len() <= WINDOW);
        let mut cache = json!({});
        remember(&mut cache, first);
        remember(&mut cache, second);
        for n in 2..=6 {
            remember(&mut cache, read(n, "", 0));
        }
        let mut resume = json!({});
        save(&cache, &mut resume).unwrap();
        assert!(!resume.to_string().contains("mark_"));
        restore(&project, &mut resume).unwrap();
        assert_eq!(resume, cache);
        let changes = (2..=6)
            .map(|i| Replacement {
                before: format!("p{i}={i}"),
                after: format!("p{i}=0"),
            })
            .collect();
        let edit = checked_patch(&resume, &project, changes).unwrap();
        assert!(permits(&cache, &project, &edit));
        let bad = vec![Replacement {
            before: "p2=2\np3=3".into(),
            after: "p2=p3=0".into(),
        }];
        assert!(checked_patch(&resume, &project, bad).is_none());
    }
}
