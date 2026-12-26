#!/usr/bin/env python3
"""Shared point picking and HTTP receipt helpers for the archived A/B geometry."""
from importlib import import_module
import math

review = import_module("check-review")
cad = import_module("check-cad-review")
button, choose = review.button, review.choose


def click_counterbore_wall(page):
    model = cad.focused(page)
    button(model, "适合窗口").click()
    # Project the far wall at Z=5 mm using the CAD-to-view axes and the
    # existing fit camera. The actual browser click must raycast to face-0011.
    back = (0.32, 0.86, 1.24)
    nx, ny, nz = (axis / math.hypot(*back) for axis in back)
    side = math.hypot(nx, nz)
    right = (nz / side, 0, -nx / side)
    up = (-ny * nx / side, side, -ny * nz / side)
    point = (18 - 3.5 * nx / side, 2, -18 - 3.5 * nz / side)
    rect = model.get_by_label("3D 模型画布", exact=True).bounding_box()
    scale = min(rect["width"], rect["height"]) / (48 * 1.55)
    u, v = (sum(a * b for a, b in zip(point, axis, strict=True)) for axis in (right, up))
    page.mouse.click(rect["x"] + rect["width"] / 2 + u * scale,
                     rect["y"] + rect["height"] / 2 - v * scale)
    review.selected(page, review.FACE)


def request_from_click(page, suffix, action):
    with page.expect_response(lambda response: response.url.endswith(suffix) and response.request.method == "POST",
                              timeout=60000) as received:
        action()
    response = received.value
    assert response.status == 201, (suffix, response.status, response.text())
    return response.json()
