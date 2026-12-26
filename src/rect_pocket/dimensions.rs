//! Independent text evidence for one centered, axis-aligned blind pocket.
//! Consume the entire command. A number has meaning only under a label in
//! its stock/pocket clause or as the one quantity a bound question requested.
use super::Binding;
use crate::store::{Error, Result};
pub(crate) const FIELDS: [(&str, &str); 6] = [
    ("stock_length_mm", "板长"),
    ("stock_width_mm", "板宽"),
    ("stock_thickness_mm", "板厚"),
    ("pocket_length_mm", "槽长"),
    ("pocket_width_mm", "槽宽"),
    ("pocket_depth_mm", "槽深"),
];

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub(crate) struct Dimensions(pub(crate) [Option<i64>; 6]);

pub(crate) fn unsupported() -> Error {
    Error::new(
        422,
        "unsupported_selected_request",
        "目前只支持在板顶面居中开一个矩形盲槽，暂不支持偏移。请用阿拉伯数字标注板长、板宽、板厚、槽长、槽宽和槽深，每项带毫米或 mm，最多两位小数。",
    )
}

fn outside() -> Error {
    Error::new(
        422,
        "outside_driver_range",
        "板长和板宽各为 10–200 毫米，板厚 3–50 毫米。槽长、槽宽和四边余料各至少 1 毫米，槽深至少 0.1 毫米，底厚须大于 1 毫米。居中位置须精确到 0.01 毫米。",
    )
}

// Both model tokens and user numbers must be plain decimals. Never round
// through a floating point representation to decide if a proposal matches.
pub(crate) fn hundredths(token: &str) -> Option<i64> {
    let (whole, fraction) = token.split_once('.').unwrap_or((token, "0"));
    if whole.is_empty()
        || !(1..=2).contains(&fraction.len())
        || !whole
            .bytes()
            .chain(fraction.bytes())
            .all(|b| b.is_ascii_digit())
    {
        return None;
    }
    let cents = fraction.parse::<i64>().ok()? * if fraction.len() == 1 { 10 } else { 1 };
    whole
        .parse::<i64>()
        .ok()?
        .checked_mul(100)?
        .checked_add(cents)
}

fn quantity(text: &str) -> Result<(i64, &str)> {
    let text = text.trim_start();
    let end = text
        .bytes()
        .take_while(|b| b.is_ascii_digit() || *b == b'.')
        .count();
    let n = hundredths(&text[..end]).ok_or_else(unsupported)?;
    let tail = text[end..].trim_start();
    let rest = tail
        .strip_prefix("毫米")
        .or_else(|| tail.strip_prefix("mm"))
        .ok_or_else(unsupported)?;
    Ok((n, rest.trim_start()))
}

fn prefix<'a>(text: &'a str, choices: &[&str]) -> Option<&'a str> {
    choices
        .iter()
        .find_map(|s| text.strip_prefix(s))
        .map(str::trim_start)
}

fn optional<'a>(text: &'a str, choices: &[&str]) -> &'a str {
    prefix(text, choices).unwrap_or(text)
}

fn clause(text: &str) -> &str {
    text.trim_matches(|c: char| c.is_whitespace() || matches!(c, ',' | '，' | '、' | '；' | ';'))
}

#[derive(Clone, Copy)]
enum Scope {
    Stock,
    Pocket,
    Explicit,
}

impl Scope {
    fn label(self, s: &str) -> Result<(usize, &str)> {
        // Bare length/width are meaningful only inside a named clause.
        let indices = match self {
            Self::Stock => 0..3,
            Self::Pocket => 3..6,
            Self::Explicit => 0..6,
        };
        for i in indices {
            let rest = s.strip_prefix(FIELDS[i].1).or_else(|| {
                if matches!(self, Self::Explicit) {
                    None
                } else {
                    s.strip_prefix(["长", "宽", "厚", "长", "宽", "深"][i])
                }
            });
            if let Some(tail) = rest {
                let tail = optional(tail, &["度"]);
                return Ok((
                    i,
                    optional(tail.trim_start(), &["为", "是", "：", ":", "="]),
                ));
            }
        }
        Err(unsupported())
    }
}

impl Dimensions {
    fn labeled(&mut self, mut s: &str, scope: Scope) -> Result<()> {
        s = clause(s);
        while !s.is_empty() {
            let (index, value) = scope.label(s)?;
            let (n, tail) = quantity(value)?;
            if self.0[index].replace(n).is_some() {
                return Err(unsupported());
            }
            s = clause(tail);
        }
        Ok(())
    }

    fn description(&mut self, text: &str) -> Result<()> {
        let text = optional(text, &["请", "麻烦"]);
        let text = optional(text, &["帮我", "给我", "我想要", "我想", "我要"]);
        let text = optional(text, &["做", "制作", "画", "创建", "新建", "生成", "设计"]);
        let text = optional(text, &["一块", "一个"]);
        let (board, pocket) = text.split_once("顶面居中").ok_or_else(unsupported)?;
        let board = board.trim_end();
        let board = clause(board.strip_suffix('在').unwrap_or(board));
        let tail = if let Some((before, after)) = board
            .split_once("的矩形板")
            .or_else(|| board.split_once("的板"))
        {
            self.labeled(before, Scope::Stock)?;
            after
        } else {
            prefix(board, &["矩形板", "板"]).ok_or_else(unsupported)?
        };
        self.labeled(tail, Scope::Stock)?;
        let pocket =
            prefix(pocket.trim_start(), &["开设", "开", "加工", "挖"]).ok_or_else(unsupported)?;
        let pocket = optional(pocket, &["一个", "单个", "一处"]);
        let pocket = optional(pocket, &["与板边平行的", "平行于板边的"]);
        let (before, after) = pocket.split_once("矩形盲槽").ok_or_else(unsupported)?;
        let before = before.trim_end();
        self.labeled(before.strip_suffix('的').unwrap_or(before), Scope::Pocket)?;
        // A final joint list may describe both features, but then each
        // quantity needs its full label, even when the list is reordered.
        self.labeled(
            after,
            if after.contains('板') {
                Scope::Explicit
            } else {
                Scope::Pocket
            },
        )
    }

    pub(crate) fn parse(text: &str, prior: Option<Self>) -> Result<Self> {
        if text.len() > 512 {
            return Err(unsupported());
        }
        let text = text.trim();
        let text = text
            .strip_suffix(['。', '.', '！', '!'])
            .unwrap_or(text)
            .trim_end();
        let mut dims = prior.unwrap_or_default();
        match prior {
            None => dims.description(text)?,
            Some(previous) => {
                let missing = previous.missing();
                if missing.len() == 1 && text.as_bytes().first().is_some_and(u8::is_ascii_digit) {
                    let (n, rest) = quantity(text)?;
                    if !rest.is_empty() {
                        return Err(unsupported());
                    }
                    dims.0[missing[0]] = Some(n);
                } else {
                    dims.labeled(text, Scope::Explicit)?;
                    if dims == previous {
                        return Err(unsupported());
                    }
                }
            }
        }
        dims.validate()?;
        Ok(dims)
    }

    pub(crate) fn validate(self) -> Result<()> {
        let bounds = [
            1000..=20000,
            1000..=20000,
            300..=5000,
            100..=19800,
            100..=19800,
            10..=4899,
        ];
        if self
            .0
            .into_iter()
            .zip(bounds)
            .any(|(n, range)| n.is_some_and(|v| !range.contains(&v)))
        {
            return Err(outside());
        }
        for i in 0..2 {
            if let (Some(outer), Some(inner)) = (self.0[i], self.0[i + 3])
                && (outer - inner < 200 || (outer - inner) % 2 != 0)
            {
                return Err(outside());
            }
        }
        if let (Some(t), Some(d)) = (self.0[2], self.0[5])
            && d >= t - 100
        {
            return Err(outside());
        }
        Ok(())
    }

    pub(crate) fn binding(self) -> Result<Option<Binding>> {
        let [Some(l), Some(w), Some(t), Some(dx), Some(dy), Some(d)] = self.0 else {
            return Ok(None);
        };
        self.validate()?;
        Binding::created([l, w, t, (l - dx) / 2, (w - dy) / 2, dx, dy, d])
            .map(Some)
            .map_err(|_| outside())
    }

    pub(crate) fn missing(self) -> Vec<usize> {
        (0..6).filter(|&i| self.0[i].is_none()).collect()
    }

    pub(crate) fn pending(self) -> Vec<&'static str> {
        self.missing().into_iter().map(|i| FIELDS[i].0).collect()
    }
}
