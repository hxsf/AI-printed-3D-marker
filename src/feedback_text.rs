//! Bounded late user prose, serialized as inert JSON, never HTML or a URL request.
use crate::{
    feedback_content::clean_text,
    store::{Error, Result, text},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

pub(crate) const MAX_BODY_BYTES: usize = 16 * 1024;
const MAX_BLOCKS: usize = 64;

#[derive(Deserialize, Serialize)]
#[serde(tag = "format", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Body {
    Markdown { text: String },
    RichText { blocks: Vec<Block> },
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Block {
    #[serde(rename = "type")]
    kind: BlockKind,
    text: String,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum BlockKind {
    Paragraph,
    Heading,
    Quote,
    Code,
    Bullet,
}

impl Body {
    pub(crate) fn project(&self) -> Result<Value> {
        if serde_json::to_vec(self)?.len() > MAX_BODY_BYTES {
            return Err(Error::invalid(
                "Feedback body exceeds 16 KiB serialized JSON",
            ));
        }
        let mut redactions = 0;
        let mut truncations = 0;
        let mut clean = |value: &str, maximum| -> Result<String> {
            text(value, "body text", maximum)?;
            let (value, stats) = clean_text(value, maximum);
            redactions += stats["redactions"].as_u64().unwrap_or(0);
            truncations += stats["truncations"].as_u64().unwrap_or(0);
            Ok(value)
        };
        let body = match self {
            Self::Markdown { text: value } => {
                let lower = value.to_ascii_lowercase();
                if value.contains('<')
                    || value.contains("![")
                    || ["javascript:", "vbscript:", "data:", "file:"]
                        .iter()
                        .any(|s| lower.contains(s))
                {
                    return Err(Error::invalid(
                        "Feedback Markdown excludes HTML, image embeds and active/local resource schemes; select uploaded images explicitly",
                    ));
                }
                json!({"format":"markdown","text":clean(value,MAX_BODY_BYTES)?})
            }
            Self::RichText { blocks } => {
                if blocks.is_empty() || blocks.len() > MAX_BLOCKS {
                    return Err(Error::invalid(
                        "Rich text requires 1..=64 plain text blocks",
                    ));
                }
                let mut rows = Vec::new();
                for block in blocks {
                    rows.push(json!({"type":block.kind,"text":clean(&block.text,4096)?}));
                }
                json!({"format":"rich_text","blocks":rows})
            }
        };
        Ok(json!({"schema":"feedback-user-body/v1","body":body,
            "filtering":{"redactions":redactions,"truncations":truncations},
            "rendering":"inert JSON text; no HTML rendering or automatic resource requests"}))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn body(value: Value) -> Result<Value> {
        serde_json::from_value::<Body>(value)
            .map_err(|_| Error::invalid("Invalid body"))?
            .project()
    }

    #[test]
    fn feedback_text_supports_bounded_markdown_and_typed_blocks() {
        let v = body(json!({"format":"markdown","text":"## 实际结果\n**成功**，但孔里有支撑。"}))
            .unwrap();
        assert_eq!(v["body"]["format"], "markdown");
        let v=body(json!({"format":"rich_text","blocks":[{"type":"heading","text":"预期"},{"type":"paragraph","text":"只改选中的孔"}]})).unwrap();
        assert_eq!(v["body"]["blocks"].as_array().unwrap().len(), 2);
    }

    #[test]
    fn feedback_text_rejects_active_markup_unknown_shapes_and_limits() {
        for value in [
            "<img src='https://invalid.test/pixel'>",
            "![picture](https://invalid.test/x)",
            "[open](javascript:alert(1))",
            "[file](file:///tmp/a)",
        ] {
            assert!(body(json!({"format":"markdown","text":value})).is_err());
        }
        for value in [
            json!({"format":"html","text":"hello"}),
            json!({"format":"markdown","text":"hi","url":"https://invalid.test"}),
            json!({"format":"rich_text","blocks":[{"type":"image","text":"x"}]}),
            json!({"format":"rich_text","blocks":[]}),
            json!({"format":"markdown","text":"a".repeat(MAX_BODY_BYTES)}),
            json!({"format":"rich_text","blocks":[{"type":"code","text":"a".repeat(4097)}]}),
        ] {
            assert!(body(value).is_err());
        }
        let blocks = vec![json!({"type":"bullet","text":"a"}); 65];
        assert!(body(json!({"format":"rich_text","blocks":blocks})).is_err());
    }

    #[test]
    fn feedback_text_filters_declared_credentials_without_rendering() {
        let v=body(json!({"format":"rich_text","blocks":[{"type":"code","text":"api_key=public-synthetic-sentinel"}]})).unwrap();
        assert_eq!(v["body"]["blocks"][0]["text"], "[REDACTED]");
        assert_eq!(v["filtering"]["redactions"], 1);
    }
}
