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
fn only_an_authorized_standalone_answer_narrows_the_schema() {
    let mut obs = json!({
        "clarification": {"need": ClarificationNeed::SourceWasherThickness},
        "parameters": [{"id": "hole_diameter_mm", "unit": "mm"}, {"id": "thickness_mm", "unit": "mm"}],
    });
    for text in ["2 mm", "7.25毫米。", "  10.50 mm  "] {
        obs["text"] = json!(text);
        assert_eq!(absolute_answer(&obs), Some("thickness_mm"));
    }
    for text in [
        "5",
        "+5 mm",
        "5.001 mm",
        "5 cm",
        "厚度增加 5 mm",
        "试试 5 mm",
    ] {
        obs["text"] = json!(text);
        assert_eq!(absolute_answer(&obs), None, "{text}");
    }
    obs["text"] = json!("6 mm");
    obs["parameters"][1]["unit"] = json!("cm");
    assert_eq!(absolute_answer(&obs), None);
    obs["parameters"].as_array_mut().unwrap().pop();
    assert_eq!(absolute_answer(&obs), None);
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

// Exercise the exact declaration -> checked literal boundary independently
// of the archive producer. Both shapes contain SIDE_MM in dimensions.py.
fn washer_profile(declare_side: bool) -> Profile {
    let mut parameters = vec![
        json!({"id":"hole_diameter_mm","unit":"mm","minimum":2,"maximum":36,"step":0.01,
            "source":{"path":"dimensions.py","symbol":"HOLE_DIAMETER_MM"}}),
        json!({"id":"thickness_mm","unit":"mm","minimum":1,"maximum":30,"step":0.01,
            "source":{"path":"dimensions.py","symbol":"THICKNESS_MM"}}),
    ];
    if declare_side {
        parameters.push(
            json!({"id":"side_mm","unit":"mm","minimum":12,"maximum":200,"step":0.01,
            "source":{"path":"dimensions.py","symbol":"SIDE_MM"}}),
        );
    }
    let declaration = json!({"schema":crate::source_parameters::PROFILE,"parameters":parameters});
    let files = std::collections::BTreeMap::from([
        (
            "source/editable_parameters.py".into(),
            format!("r\"\"\"\n{declaration}\n\"\"\"\n").into_bytes(),
        ),
        (
            "source/dimensions.py".into(),
            b"SIDE_MM = 40\nHOLE_DIAMETER_MM = 8\nTHICKNESS_MM = 4\n".to_vec(),
        ),
    ]);
    Profile::from_verified("a".repeat(40), &files).unwrap()
}

fn side_request(
    text: &str,
    op: Operation,
    operand: f64,
    old: Option<f64>,
    declared: bool,
) -> std::result::Result<CheckedEdit, &'static str> {
    let profile = washer_profile(declared);
    let observation = json!({"text":text,"parameters":profile.entries()});
    checked_edit(&observation, profile, "side_mm".into(), op, operand, old)
}

#[test]
fn side_edit_checks_the_named_dimension_and_changes_one_literal() {
    use Operation::*;
    for (text, op, amount, direct) in [
        ("把边长改为 46 mm", Set, 46.0, true),
        ("将方垫片的外形边长改到46毫米", Set, 46.0, true),
        ("side_mm += 6 mm", Increase, 6.0, true),
        ("把外形边长增加6毫米", Increase, 6.0, true),
        ("边长试试 46 mm", Set, 46.0, false),
        ("希望把边长增加 6 毫米", Increase, 6.0, false),
        ("边长增加到46毫米", Set, 46.0, false),
    ] {
        let old = (op != Set).then_some(40.0);
        let checked = side_request(text, op, amount, old, true).unwrap();
        assert_eq!(checked.direct, direct, "{text}");
        assert_eq!(checked.change.target_value, 46.0);
        assert_eq!(checked.change.current_value, 40.0);
        let [edit] = checked.goal.edits.as_slice() else {
            panic!("single edit required")
        };
        assert_eq!(edit.path(), "dimensions.py");
        assert_eq!(
            edit.apply(Some(
                "SIDE_MM = 40\nHOLE_DIAMETER_MM = 8\nTHICKNESS_MM = 4\n"
            ))
            .unwrap(),
            "SIDE_MM = 46\nHOLE_DIAMETER_MM = 8\nTHICKNESS_MM = 4\n"
        );
        assert_eq!(
            side_request(text, op, amount, old, false).err(),
            Some(VALUE)
        );
    }
    let reply = r#"{"edit":{"parameter_id":"side_mm","value":46}}"#;
    assert_eq!(
        check("边长改为46毫米", reply, None, true).err(),
        Some(VALUE)
    );
    assert_eq!(check("边长改为5毫米", SET, None, false).err(), Some(TARGET));
    assert_eq!(
        check(
            "想调整边长",
            r#"{"ask":{"need":"source_washer_thickness"}}"#,
            None,
            false
        )
        .err(),
        Some(INVALID)
    );
}

#[test]
fn side_change_requires_matching_intent_and_respects_the_hole_clearance() {
    use Operation::*;
    for (text, op, operand, old, reason) in [
        ("边长改为46毫米", Increase, 46.0, Some(40.0), OPERATION),
        ("边长增加到46毫米", Increase, 46.0, Some(40.0), OPERATION),
        ("把边长减少6毫米", Increase, 6.0, Some(40.0), OPERATION),
        ("边长增加6毫米", Increase, 6.0, Some(41.0), CURRENT),
        ("边长改为46毫米", Set, 47.0, None, VALUE),
        ("边长增加到36毫米", Set, 36.0, None, OPERATION),
        ("边长减少到46毫米", Set, 46.0, None, OPERATION),
        ("厚度改为16毫米", Set, 16.0, None, TARGET),
        ("边长和厚度改为16毫米", Set, 16.0, None, TARGET),
        ("不要把边长改为46毫米", Set, 46.0, None, TARGET),
        ("边长改为46", Set, 46.0, None, VALUE),
        ("边长改为46 cm", Set, 46.0, None, VALUE),
        ("边长改为46.001 mm", Set, 46.0, None, VALUE),
        ("边长改为46或48毫米", Set, 46.0, None, VALUE),
        ("边长改为40毫米", Set, 40.0, None, VALUE),
        ("边长减少28.01毫米", Decrease, 28.01, Some(40.0), VALUE),
        ("边长改为200.01毫米", Set, 200.01, None, VALUE),
    ] {
        assert_eq!(
            side_request(text, op, operand, old, true).err(),
            Some(reason),
            "{text}"
        );
    }
    for (text, amount, expected) in [
        ("边长减少28毫米", 28.0, 12.0),
        ("side_mm -= 0.01 mm", 0.01, 39.99),
    ] {
        let checked = side_request(text, Decrease, amount, Some(40.0), true).unwrap();
        assert_eq!(checked.change.target_value, expected);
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
