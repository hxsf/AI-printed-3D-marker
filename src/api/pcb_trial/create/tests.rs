use super::*;
use crate::conversation::MessageInput;
use std::path::PathBuf;

const OPEN: &str =
    "做一块长84毫米、宽54毫米、厚13毫米的板，顶面居中开一个长26毫米、宽18毫米的矩形盲槽。";
const FULL: &str = "做一块长84毫米、宽54毫米、厚13毫米的板，顶面居中开一个长26毫米、宽18毫米的矩形盲槽，槽深4毫米。";
const OTHER: &str = "做一块板，板长72.5毫米，板宽43.5毫米，板厚9.5毫米，顶面居中开一个矩形盲槽，槽长20.5毫米，槽宽13.5毫米，槽深2.75毫米。";
const PROPOSAL: &str = r#"{"decision":{"kind":"create","dimensions":{"stock_length_mm":84,"stock_width_mm":54,"stock_thickness_mm":13,"pocket_length_mm":26,"pocket_width_mm":18,"pocket_depth_mm":4}}}"#;

#[test]
fn interoperable_spec_and_no_synthetic_upload() -> Result<()> {
    let first = Inquiry::new(OPEN, None)?;
    assert_eq!(
        first.payload(OPEN),
        json!({"instructions":KIND,"input":{
        "text":OPEN,"known_mm":{},"pending":[],"schema":"rect-pocket-create-input/v1"}})
    );
    let answer = Inquiry::new("4 毫米", Some(first.dimensions))?;
    assert_eq!(
        answer.payload("4 毫米"),
        json!({"instructions":KIND,"input":{
        "text":"4 毫米","schema":"rect-pocket-create-input/v1",
        "known_mm":{"stock_length_mm":84,"stock_width_mm":54,"stock_thickness_mm":13,
        "pocket_length_mm":26,"pocket_width_mm":18},"pending":["pocket_depth_mm"]}})
    );
    let a = answer.validate(PROPOSAL.as_bytes())?.unwrap();
    assert_eq!(a, Inquiry::new(FULL, None)?.dimensions.binding()?.unwrap());
    assert_eq!(a.dims100, [8400, 5400, 1300, 2900, 1800, 2600, 1800, 400]);
    assert_eq!(
        a.input_sha256,
        "8f2a2f8e3031ec5cd00f1a3d4b40109d93d4b6e275f7ff67cdc45fcc35b58fd9"
    );
    assert_eq!(
        json!(a)["chain_sha256"],
        "662863474efd8eeb87a2077aa55dc9ead20cf2c634dad6c06c725a5bf8401ac0"
    );
    assert_eq!(a.volume(), 57096.);
    let list = "我想制作一块矩形板，在顶面居中开一个与板边平行的矩形盲槽，槽长26mm、板宽54mm、槽深4mm、板厚13mm、槽宽18mm、板长84mm。";
    assert_eq!(Inquiry::new(list, None)?.dimensions.binding()?.unwrap(), a);
    assert!(Inquiry::new(&list.replace("槽长", "长"), None).is_err());
    assert!(Inquiry::new(&list.replace("平行", "垂直"), None).is_err());
    let missing = Inquiry::new(&OTHER.replace("板厚9.5毫米，", ""), None)?.dimensions;
    let answer = Inquiry::new("9.50 mm", Some(missing))?;
    assert_eq!(
        answer.payload("9.50 mm")["input"]["pending"],
        json!(["stock_thickness_mm"])
    );
    let b = answer.dimensions.binding()?.unwrap();
    assert_eq!(b, Inquiry::new(OTHER, None)?.dimensions.binding()?.unwrap());
    assert_eq!(b.dims100, [7250, 4350, 950, 2600, 1500, 2050, 1350, 275]);
    assert_eq!(
        b.input_sha256,
        "f758a79f0db96ea3ba0c4b48eb36ad89c756ad17293b66f8e08855a6d677a727"
    );
    assert_eq!(b.volume(), 29199.5625);
    let changed = OTHER.replace("72.5毫米", "72.54 mm");
    let c = Inquiry::new(&changed, None)?.dimensions.binding()?.unwrap();
    assert_eq!(c.dims100, [7254, 4350, 950, 2602, 1500, 2050, 1350, 275]);
    assert_ne!(b.input_sha256, c.input_sha256);
    Ok(())
}

#[test]
fn each_question_has_exact_evidence_and_scoped_answers() -> Result<()> {
    let a = Inquiry::new(&OPEN.replace("、厚13毫米", ""), None)?;
    assert_eq!(
        a.validate(
            br#"{"decision":{"kind":"ask","missing":["pocket_depth_mm","stock_thickness_mm"]}}"#
        )?,
        None
    );
    assert!(Inquiry::new("4毫米", Some(a.dimensions)).is_err());
    assert!(Inquiry::new("板长84毫米，槽深4毫米", Some(a.dimensions)).is_err());
    let part = Inquiry::new("板厚13毫米", Some(a.dimensions))?;
    assert_eq!(part.dimensions, Inquiry::new(OPEN, None)?.dimensions);
    assert_eq!(
        Inquiry::new("槽深4毫米、板厚13mm", Some(a.dimensions))?.dimensions,
        Inquiry::new(FULL, None)?.dimensions
    );
    for text in [
        FULL,
        "槽宽18毫米",
        "板厚4毫米",
        "4",
        "4.000mm",
        "-4mm",
        "4毫米，5毫米",
        "4厘米",
        "4毫米，开孔",
        "4mm2",
        "4e0mm",
        "深4mm",
        "四毫米",
    ] {
        assert!(Inquiry::new(text, Some(part.dimensions)).is_err(), "{text}");
    }
    assert!(Inquiry::new("4毫米", None).is_err());
    for proposal in [
        r#"{"decision":{"kind":"ask","missing":["stock_thickness_mm"]}}"#,
        r#"{"decision":{"kind":"ask","missing":["pocket_depth_mm","pocket_depth_mm"]}}"#,
        r#"{"decision":{"kind":"ask","missing":["pocket_depth_mm"],"question":"trust me"}}"#,
        r#"{"decision":{"kind":"ask","missing":[],"missing":["pocket_depth_mm"]}}"#,
        PROPOSAL,
    ] {
        assert!(part.validate(proposal.as_bytes()).is_err(), "{proposal}");
    }
    assert!(
        part.validate(br#"{"decision":{"kind":"ask","missing":["pocket_depth_mm"]}}"#)?
            .is_none()
    );
    Ok(())
}

#[test]
fn consume_entire_intent_without_rounding_or_extra_operations() -> Result<()> {
    for (source, replacement) in [
        ("顶面居中", "顶面"),
        ("顶面居中", "居中"),
        ("顶面居中", "顶面居中偏左"),
        ("一个", "两个"),
        ("槽深", "挖孔，槽深"),
        ("矩形盲槽", "矩形通槽"),
        ("槽深", "偏移2mm，槽深"),
        ("槽深", "槽深4毫米，槽深"),
        ("厚13毫米", "厚13毫米，厚12毫米"),
        ("长84", "槽长84"),
        ("84毫米", "84"),
        ("84毫米", "84英寸"),
        ("84毫米", "84.01毫米"),
        ("宽18", "宽18.01"),
        ("宽18", "宽52.02"),
        ("84毫米", "201毫米"),
        ("厚13", "厚2"),
        ("厚13", "厚50.01"),
        ("宽18", "宽0.98"),
        ("4毫米。", "12毫米。"),
        ("4毫米。", "13毫米。"),
        ("4毫米。", "0.09毫米。"),
        ("4毫米。", "4.000毫米。"),
        ("4毫米。", "4毫米。另加孔"),
        ("4毫米。", "999999999999999999999999999999999毫米。"),
        ("4毫米。", "4毫米，7。"),
    ] {
        let text = FULL.replace(source, replacement);
        assert!(Inquiry::new(&text, None).is_err(), "{text}");
    }
    assert!(Inquiry::new(&format!("{FULL}{}", " ".repeat(512)), None).is_err());
    for d in ["0.10", "11.99"] {
        assert!(
            Inquiry::new(&FULL.replace("4毫米。", &format!("{d}mm。")), None)?
                .dimensions
                .binding()?
                .is_some()
        );
    }
    let command = "请帮我制作一块矩形板，板长10mm，板宽10mm，板厚3mm，在顶面居中开设一个矩形盲槽，槽长8mm，槽宽8mm，槽深为0.10mm";
    assert_eq!(
        Inquiry::new(command, None)?
            .dimensions
            .binding()?
            .unwrap()
            .dims100,
        [1000, 1000, 300, 100, 100, 800, 800, 10]
    );
    Ok(())
}

#[test]
fn model_decimals_and_all_keys_are_verified_before_deserialization_can_round() -> Result<()> {
    let full = Inquiry::new(FULL, None)?;
    for v in [
        "4.5",
        "4e0",
        "4.000",
        "4.00000000000000001",
        r#""4""#,
        "null",
        "true",
        "[4]",
        r#"4,"pocket_depth_mm":4"#,
        r#"4,"pocket_depth_\u006dm":4"#,
        r#"4,"axis":"Z""#,
    ] {
        let proposal = PROPOSAL.replace(":4}", &format!(":{v}}}"));
        assert!(full.validate(proposal.as_bytes()).is_err(), "{proposal}");
    }
    for bad in [
        PROPOSAL
            .replace(":84", ":54")
            .replace("width_mm\":54", "width_mm\":84"),
        PROPOSAL
            .replace(":26", ":18")
            .replace("width_mm\":18", "width_mm\":26"),
        PROPOSAL
            .replace(":26", ":84")
            .replace("stock_length_mm\":84", "stock_length_mm\":26"),
        PROPOSAL.replace("\"kind\":", r#""python":"x","kind":"#),
        PROPOSAL.replace("\"decision\":", r#""decision":null,"decision":"#),
        PROPOSAL.replace("\"decision\":", r#""offset":1,"decision":"#),
        PROPOSAL.replace("create", "ask"),
        format!("{PROPOSAL}{}", " ".repeat(4096)),
    ] {
        assert!(full.validate(bad.as_bytes()).is_err(), "{bad}");
    }
    assert!(
        full.validate(PROPOSAL.replace(":4}", ":4.00}").as_bytes())?
            .is_some()
    );
    let rejected = full
        .validate(br#"{"decision":{"kind":"reject","reason":"unsupported_request"}}"#)
        .unwrap_err();
    assert_eq!(rejected.code, "unsupported_selected_request");
    Ok(())
}

#[test]
fn sends_reject_ambiguous_target_and_digest_binds_the_original_bytes() -> Result<()> {
    let id = Uuid::new_v4().to_string();
    let submission = Uuid::new_v4().to_string();
    let make = |obj: &str| {
        format!(
            r#"{{"submission_id":"{submission}","text":"4 mm","attachments":[],"source_context":{},"pocket_create":{obj}}}"#,
            json!(blank_context())
        )
    };
    for obj in [
        "null".into(),
        "{}".into(),
        format!(r#"["{id}"]"#),
        format!(r#"{{"project_id":"{id}","reply_to":null}}"#),
        format!(r#"{{"project_id":"{id}","project_id":"{id}"}}"#),
        format!(r#"{{"project_id":"{id}","dimensions":{{}}}}"#),
        format!(r#"{{"project_id":"{id}","reply_to":"wrong"}}"#),
    ] {
        assert!(
            serde_json::from_str::<MessageInput>(&make(&obj)).is_err(),
            "{obj}"
        );
    }
    let input: MessageInput = serde_json::from_str(&make(&format!(r#"{{"project_id":"{id}"}}"#)))?;
    let digest = hash(&serde_json::to_vec(&input)?);
    let target = input.pocket_create.unwrap();
    assert_eq!(
        crate::conversation::create_digest(&submission, "4 mm", &target)?,
        digest
    );
    assert_ne!(
        crate::conversation::create_digest(&submission, "4mm", &target)?,
        digest
    );
    Ok(())
}

// Launched only by the local contract test. The entire router, setting
// generations, SQLite and unnamed host channel are the production ones.
#[tokio::test]
#[ignore = "fixture for tests/selected_create_api.py --test-bin"]
async fn controlled_router() {
    let root = PathBuf::from(std::env::var_os("MARKER_CREATE_TEST_DATA").unwrap());
    let python = PathBuf::from(std::env::var_os("MARKER_CREATE_TEST_CAD").unwrap());
    selected::tests::CREATE_PEER
        .set(root.join("model.sock"))
        .unwrap();
    let store = Arc::new(Store::open(root).unwrap());
    let _owner = store.start_single_worker().unwrap();
    let app = crate::api::router_with_remote_worker(store, Some(python));
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    println!("LISTENING http://{}", listener.local_addr().unwrap());
    axum::serve(listener, app).await.unwrap();
}
