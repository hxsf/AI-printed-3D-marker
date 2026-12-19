use super::*;

const SET: &str = r#"{"edit":{"parameter_id":"thickness_mm","value":5}}"#;
const ADD: &str = r#"{"adjust":{"parameter_id":"thickness_mm","operation":"increase","unit":"mm","current_value":4,"amount":1}}"#;

// A verified recipe is the only source of declared IDs, units and values.
fn check(
    text: &str,
    reply: &str,
    need: Option<ClarificationNeed>,
    legacy: bool,
) -> std::result::Result<Decision, &'static str> {
    let mut parent = json!({"command":"create_cad_source_project","side_mm":40,"thickness_mm":4,"hole_diameter_mm":8});
    if legacy {
        parent["diameter_only"] = json!(true);
    }
    let project = ProjectGoal::read_frozen_parent(parent).unwrap();
    let files = project
        .files()
        .into_iter()
        .map(|(name, body)| (format!("source/{name}"), body.into_bytes()))
        .collect();
    let profile = Profile::from_verified("a".repeat(40), &files).unwrap();
    let actual =
        json!({"text":text, "parameters":profile.entries(), "clarification":{"need":need}});
    validate(
        parse_reply(format!(r#"{{"decision":{reply}}}"#).as_bytes())?,
        &actual,
        project,
        profile,
    )
}

fn patch(decision: Decision) -> ParameterEdit {
    let Decision::Patch(goal) = decision else {
        panic!("expected a checked patch")
    };
    SourceGoal::read(&goal).unwrap().parameter.unwrap()
}

#[test]
fn one_explicit_millimetre_value_without_rounding() {
    assert_eq!(explicit_mm("厚度 5.25 毫米。", false), Some(("厚度", 5.25)));
    assert_eq!(explicit_mm("5.00 mm", true), Some(("", 5.0)));
    for text in [
        "5 mm",
        "「5 mm」",
        "厚度 5",
        "厚度 5 cm",
        "厚度 5.001 mm",
        "厚度 5e0 mm",
        "厚度 +5 mm",
        "厚度 −5 mm",
        "厚度 ４.5 mm",
        "厚度 5 mm 或 6 mm",
        "厚度 5 mm²",
        "厚度 5 mm，顺便改孔",
        "厚度 5 mm/秒",
        "厚度 5 mm 毫米",
        "厚度 5毫米左右",
    ] {
        assert_eq!(explicit_mm(text, false), None, "{text}");
    }
}

#[test]
fn target_and_operator_are_independent_of_the_number() {
    let wrong = SET.replace("thickness_mm", "hole_diameter_mm");
    for (text, reply, reason) in [
        ("把厚度改为 5 mm", wrong.as_str(), TARGET),
        ("把厚度增加 1 mm", &SET.replace("5", "1"), OPERATION),
        ("把厚度减少 2 mm", &SET.replace("5", "2"), OPERATION),
        ("thickness_mm = 1 mm", ADD, OPERATION),
        ("thickness_mm -= 1 mm", ADD, OPERATION),
        ("increase hole diameter by 1 mm", ADD, TARGET),
        ("thickness_mm += 2 mm", ADD, VALUE),
        ("厚度增加 1 cm", ADD, VALUE),
    ] {
        assert_eq!(
            check(text, reply, None, false).err(),
            Some(reason),
            "{text}"
        );
    }
    for (text, reply) in [
        ("把厚度改为 5 mm", SET),
        ("把厚度改到 5 mm", SET),
        ("set thickness to 5 mm", SET),
        ("thickness_mm=5.00毫米", SET),
        ("把厚度增加 1 mm", ADD),
        ("increase thickness by 1 mm", ADD),
        ("thickness_mm += 1 mm", ADD),
    ] {
        let edit = patch(check(text, reply, None, false).unwrap());
        assert_eq!(edit.parameter_id, "thickness_mm");
        assert_eq!(edit.value, 5.0, "{text}");
    }
}

#[test]
fn unverified_prose_can_only_suggest_a_plan() {
    for text in [
        "不要把厚度改为 5 mm",
        "thickness and hole diameter = 5 mm",
        "could this be 5 mm",
        "厚度增加到 5 mm",
        "thickness_mm == 5 mm",
    ] {
        let Ok(Decision::Ask(Question {
            need: ClarificationNeed::SourceWasherParameter,
            proposal: Some(proposal),
        })) = check(text, SET, None, false)
        else {
            panic!("{text}")
        };
        assert_eq!(
            proposal,
            Change::new("thickness_mm".into(), Operation::Set, 4.0, 5.0)
        );
    }
    let general = Some(ClarificationNeed::SourceWasherParameter);
    for answer in ["确认", "5 mm", "yes"] {
        assert!(check(answer, SET, general, false).is_err());
    }
    let bound = Some(ClarificationNeed::SourceWasherThickness);
    assert_eq!(patch(check("5 mm", SET, bound, false).unwrap()).value, 5.0);
    assert_eq!(check("1 mm", ADD, bound, false).err(), Some(OPERATION));
    assert_eq!(
        check("孔径改为 5 mm", SET, bound, false).err(),
        Some(TARGET)
    );
}

#[test]
fn offsets_are_strict_and_checked_against_the_frozen_declaration() {
    for reply in [
        ADD.replace("increase", "set"),
        ADD.replace("increase", "multiply"),
        ADD.replace(r#""mm""#, r#""cm""#),
        ADD.replace(r#""current_value":4"#, r#""current_value":5"#),
        ADD.replace(
            r#""current_value":4"#,
            r#""current_value":4.000000000000000001"#,
        ),
        ADD.replace(r#""amount":1"#, r#""amount":1,"path":"model.py""#),
        ADD.replace(r#""amount":1"#, r#""amount":1,"amount":1"#),
        ADD.replace(r#""amount":1"#, r#""amount":1.000000000000000001"#),
        ADD.replace(r#""amount":1"#, r#""amount":1e0"#),
        ADD.replace(r#""amount":1"#, r#""amount":"1""#),
        ADD.replace(r#""amount":1"#, r#""amount":-1"#),
        r#"{"adjust":["thickness_mm","increase","mm",4,1]}"#.into(),
    ] {
        assert!(
            check("thickness_mm += 1 mm", &reply, None, false).is_err(),
            "{reply}"
        );
    }
    for (op, sign, amount, result) in [
        ("increase", "+=", "0.0100", Some(4.01)),
        ("decrease", "-=", "0.01", Some(3.99)),
        ("increase", "+=", "26", Some(30.0)),
        ("decrease", "-=", "3", Some(1.0)),
        ("increase", "+=", "26.01", None),
        ("decrease", "-=", "3.01", None),
        ("increase", "+=", "0", None),
        ("decrease", "-=", "0.001", None),
    ] {
        let reply = ADD
            .replace("increase", op)
            .replace(r#""amount":1"#, &format!(r#""amount":{amount}"#));
        let text = format!("thickness_mm {sign} {amount} mm");
        assert_eq!(
            check(&text, &reply, None, false)
                .ok()
                .map(|d| patch(d).value),
            result,
            "{text}"
        );
    }
}

#[test]
fn legacy_diameter_only_does_not_authorize_a_thickness_edit() {
    assert!(check("把厚度改为 5 mm", SET, None, true).is_err());
    assert!(check("厚度增加 1 mm", ADD, None, true).is_err());
    assert!(
        check(
            "厚度",
            r#"{"ask":{"need":"source_washer_thickness"}}"#,
            None,
            true
        )
        .is_err()
    );
    let reply = ADD
        .replace("thickness_mm", "hole_diameter_mm")
        .replace(":4,", ":8,");
    assert!(check("厚度增加 1 mm", &reply, None, true).is_err());
    let edit = patch(check("hole_diameter_mm += 1 mm", &reply, None, true).unwrap());
    assert_eq!(edit.parameter_id, "hole_diameter_mm");
    assert_eq!(edit.value, 9.0);
}
