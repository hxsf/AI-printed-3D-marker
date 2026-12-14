#!/usr/bin/env python3
"""Offline decision substitute at the Agent's executable boundary."""
import json
import sys

COMPLETE = "做个边长40毫米、厚4毫米、中心开8毫米通孔的方垫片"
INCOMPLETE = "做个 40 毫米方垫片，厚 4 毫米，给 M3 螺丝用"
FOLLOWUP = "只穿过，中心开 4 毫米通孔"


def decide(request):
    if request.get("command") == "edit_cad_source":
        assert request["text"] == "只改这个孔，直径改为 8.8 mm"
        return {"parameter_id": "hole_diameter_mm", "value": 8.8}
    assert request["schema"] == "initial-source-project-observation/v1"
    assert request["message_id"] > 0 and request["input_revision"] > 0
    text, prior = request["text"], request["clarification"]
    if text == INCOMPLETE:
        assert prior is None
        return {"ask": {"need": "initial_project_dimensions"}}
    if text == COMPLETE:
        assert prior is None
        diameter = 8
    elif text == FOLLOWUP and prior is not None:
        assert prior["text"] == INCOMPLETE and "螺纹" in prior["question"]
        assert prior["message_id"] < request["message_id"]
        assert prior["input_revision"] < request["input_revision"]
        assert prior["need"] == "initial_project_dimensions"
        diameter = 4
    else:
        return "no_action"
    return {"create": {"dimensions": {
        "side_mm": 40, "thickness_mm": 4, "hole_diameter_mm": diameter,
    }}}


if __name__ == "__main__":
    json.dump(decide(json.load(sys.stdin)), sys.stdout)
