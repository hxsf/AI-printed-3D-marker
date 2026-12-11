//! Bound recess decisions and the opt-in local initial-project decision program.
use marker_m1::{
    contract::{ClarificationNeed, RecessDialogue},
    project_dialogue::ProjectDecisionInput,
    source_project::ProjectGoal,
};
use std::{path::Path, process::Stdio, time::Duration};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

#[derive(Debug, PartialEq)]
pub(super) enum Decision {
    EditDepth(f64),
    Ask(ClarificationNeed),
}

pub(super) fn initial_project(
    api: &super::Api,
    attempt_path: &str,
    input_revision: i64,
    executable: &Path,
) -> super::Result<Option<ProjectGoal>> {
    let path = format!("{attempt_path}/initial-project-decision");
    let observation = api.get(&path)?.bytes()?;
    let output = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()?
        .block_on(async {
            tokio::time::timeout(Duration::from_secs(15), async {
                let mut child = tokio::process::Command::new(executable)
                    .env_clear()
                    .env("PATH", "/usr/local/bin:/usr/bin:/bin")
                    .stdin(Stdio::piped())
                    .stdout(Stdio::piped())
                    .stderr(Stdio::null())
                    .kill_on_drop(true)
                    .spawn()?;
                let mut input = child.stdin.take().unwrap();
                let mut stdout = child.stdout.take().unwrap().take(4097);
                let mut output = Vec::new();
                tokio::try_join!(
                    async move {
                        input.write_all(&observation).await?;
                        input.shutdown().await
                    },
                    stdout.read_to_end(&mut output)
                )?;
                drop(stdout);
                if output.len() > 4096 || !child.wait().await?.success() {
                    return Err(std::io::Error::other("Initial project decision failed"));
                }
                Ok(output)
            })
            .await
        })??;
    let decision =
        serde_json::from_slice(&output).map_err(|_| "Invalid initial project decision")?;
    let input = ProjectDecisionInput {
        input_revision,
        decision,
    };
    Ok(api
        .client
        .post(format!("{}{path}", api.url))
        .json(&input)
        .send()?
        .error_for_status()?
        .json()?)
}

pub(super) fn supported_depth(depth: f64) -> bool {
    depth > 0.0 && depth < 6.0 && depth != 1.8
}

pub(super) fn offline(input: &RecessDialogue) -> Decision {
    let request = input.text.trim().trim_end_matches(['。', '.']).trim();
    let value = if let Some(value) = request.strip_prefix("孔深改为") {
        value.trim()
    } else if matches!(request, "孔深" | "加深这个孔" | "请把孔加深") {
        return Decision::Ask(ClarificationNeed::Depth);
    } else if input.clarification.as_ref().is_some_and(|context| {
        matches!(
            context.need,
            ClarificationNeed::Depth | ClarificationNeed::ValidDepth
        )
    }) && request
        .strip_suffix("mm")
        .unwrap_or(request)
        .trim()
        .parse::<f64>()
        .is_ok()
    {
        request
    } else {
        return Decision::Ask(ClarificationNeed::Target);
    };

    let Some(depth) = value
        .strip_suffix("mm")
        .and_then(|number| number.trim().parse::<f64>().ok())
    else {
        return Decision::Ask(ClarificationNeed::Depth);
    };
    if supported_depth(depth) {
        Decision::EditDepth(depth)
    } else {
        Decision::Ask(ClarificationNeed::ValidDepth)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use marker_m1::contract::ClarificationSource;

    #[test]
    fn decisions_require_an_absolute_depth_and_reuse_only_confirmed_context() {
        let decide = |text: &str, need: Option<ClarificationNeed>| {
            offline(&RecessDialogue {
                text: text.into(),
                reference: serde_json::Value::Null, // checked by the driver before calling the substitute
                clarification: need.map(|need| ClarificationSource {
                    attempt_id: "prior".into(),
                    need,
                }),
            })
        };
        assert_eq!(decide("孔深改为 2.60 mm。", None), Decision::EditDepth(2.6));
        assert_eq!(
            decide("请把孔加深", None),
            Decision::Ask(ClarificationNeed::Depth)
        );
        assert_eq!(
            decide("孔深改为 2.60", None),
            Decision::Ask(ClarificationNeed::Depth)
        );
        assert_eq!(
            decide("孔深改为 6 mm", None),
            Decision::Ask(ClarificationNeed::ValidDepth)
        );
        assert_eq!(
            decide("孔深改为 NaN mm", None),
            Decision::Ask(ClarificationNeed::ValidDepth)
        );
        for input in ["2.60 mm", "不要改孔深改为 2.60 mm", "把孔径改为 2.60 mm"] {
            assert_eq!(
                decide(input, None),
                Decision::Ask(ClarificationNeed::Target)
            );
        }
        assert_eq!(
            decide("2.60 mm", Some(ClarificationNeed::Target)),
            Decision::Ask(ClarificationNeed::Target)
        );
        assert_eq!(
            decide("2.60 mm", Some(ClarificationNeed::Depth)),
            Decision::EditDepth(2.6)
        );
        assert_eq!(
            decide("增加 0.5 mm", Some(ClarificationNeed::Depth)),
            Decision::Ask(ClarificationNeed::Target)
        );
        assert_eq!(
            decide("把孔径改为 2.60 mm", Some(ClarificationNeed::ValidDepth)),
            Decision::Ask(ClarificationNeed::Target)
        );
    }
}
