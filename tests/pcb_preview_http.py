"""Real local PCB preview from a current archived pick, with no API writes by the adapter."""

from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit

from pcb_inspect_http import PcbTools, frozen, rearchive, run, saved_face, seed
from freecad_pcb import expected_parts, files, read

from cad_samples.freecad_pcb.archive import fingerprint, write_snapshot
from cad_samples.freecad_pcb.selected import BoardShift, PublicHarness, preview_selected
from cad_samples.snapshot import load_snapshot


def verify(client):
    with TemporaryDirectory() as directory:
        root = Path(directory)
        tools = PcbTools(root)
        original = files(root / "base")
        catalog = tools.inspect()
        site = catalog["selections"]["Board"]
        prepared = seed.prepare(root / "base/snapshot", root / "base/source")
        sid, preview = seed.archive(client.url, prepared)
        port = urlsplit(client.url).port

        def bind(version):
            route, _, _, click, save = saved_face(client, sid, version, site)
            pick = client.request("POST", route, save(click))
            return pick, PublicHarness(fingerprint(pick), (18, 6, 6), 1)

        def trial(pick, harness, old=20, dx=-4):
            answer = preview_selected(tools, api_port=port, inspection=pick,
                                      shift=BoardShift(old, dx), harness=harness)
            assert files(root / "base") == original
            if answer["status"] != "preview_only":
                assert {p.name for p in root.iterdir()} == {"base"}
            return answer

        pick, harness = bind(preview)
        before = frozen(client)
        direct = tools.inspect({"selection": site, "text": "沿装配 X 轴负方向移动 4 mm"})
        assert tools.preview({"mark": direct["mark"], "expected_old_mm": 20}) == trial(pick, None)
        assert trial(pick, None) == {"status": "awaiting_input", "missing": ["harness_clearance_basis"]}
        assert trial(pick, harness, old=19)["reason"] == "stale_parameter"
        assert trial(pick, replace(harness, minimum_gap_mm=0))["reason"] == "stale_clearance_basis"
        assert trial({**pick, "anchor_mm": site["anchor_mm"]}, harness)["reason"] == "stale_selection"
        # Observe the real failed sweep, then switch versions only after a
        # successful native recompute and before the final check.
        def observe_build(*args, **kwargs):
            nonlocal newer
            result = write_snapshot(*args, **kwargs)
            proof = result[1]
            overlaps[proof["board_x_mm"]] = proof["clearance"]["overlap_mm3"]
            if proof["clearance"]["passes"]:
                newer = rearchive(client, sid, preview, prepared)
            return result

        overlaps = {}
        newer = None
        with patch("cad_samples.freecad_pcb.write_snapshot", observe_build):
            assert trial(pick, harness, dx=-1)["reason"] == "insufficient_clearance"
            assert overlaps[19] > 0 and frozen(client) == before
            assert trial(pick, harness)["reason"] == "stale_selection"
        assert newer is not None and overlaps[16] == 0
        assert trial(pick, harness)["reason"] == "stale_selection"
        current, fresh = bind(newer)
        before = frozen(client)
        assert trial(current, harness)["reason"] == "stale_clearance_basis"
        answer = trial(current, fresh)
        assert answer["status"] == "preview_only" and answer["confirmation_required"]
        assert not answer["write_supported"] and answer["parent"] == catalog["source_version"]
        assert (answer["before_mm"], answer["after_mm"]) == (20, 16)
        assert answer["delta_mm"] == {
            "Board": [-4, 0, 0], "KnobHole": [-4, 0, 0], "Recess": [-4, 0, 0],
            "Stop": [-4, 0, 0], "Housing": [0, 0, 0], "CableOpening": [0, 0, 0]}
        output = root / answer["snapshot"]
        manifest, _, shape = load_snapshot(output)
        assert manifest["identity"] == answer["version"]["identity"]
        for actual, expected in zip(shape.Solids(), expected_parts(16), strict=True):
            assert actual.cut(expected).Volume() < 1e-7 and expected.cut(actual).Volume() < 1e-7
        proof = read(output / "provenance.json")
        mark = proof["mark"]
        assert mark["scope"] == "preview_only" and mark["harness_inspection_sha256"] == fingerprint(current)
        assert mark["inspection"] == current and mark["selection"]["anchor_mm"] == [19, 11, 12.6]
        assert mark["inspection"]["normal"] == [0, 0, 1] and mark["selection"]["reference"] == site["reference"]
        assert proof["parent"] == answer["parent"] and proof["expected_old_mm"] == 20
        overlap = mark["original_clearance"]["overlap_mm3"]
        assert abs(overlap - 15.45133223538) < 1e-7
        assert proof["clearance"]["overlap_mm3"] == 0 and abs(proof["clearance"]["gap_mm"] - 2) < 1e-7
        for version in (preview, newer):
            for artifact in version["snapshot"]["artifacts"]:
                data = client.request("GET", artifact["download_url"], raw=True)
                assert sha256(data).hexdigest() == artifact["sha256"]
        assert frozen(client) == before
        print(json.dumps({"status": answer["status"], "picked_mm": mark["selection"]["anchor_mm"],
                          "delta_mm": proof["delta_mm"], "prior_overlap_mm3": overlap,
                          "rejected_x19_overlap_mm3": overlaps[19], "clearance": proof["clearance"],
                          "worker_jobs": 0,
                          "archives_unchanged": True, "switch_during_build": "stale_selection"}))


if __name__ == "__main__":
    run(verify, __doc__)
