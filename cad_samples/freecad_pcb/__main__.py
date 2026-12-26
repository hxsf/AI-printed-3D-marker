"""Demonstrate the two local tools using only the built-in public fixture."""

import argparse
import json
from pathlib import Path

from . import PcbTools
from ..snapshot import write_json


def demo(output):
    tools = PcbTools(output, with_harness=True)
    catalog = tools.inspect()
    picked = tools.inspect({"selection": catalog["selections"]["Board"],
                            "text": "把整块控制板沿装配 X 轴负方向移动 4 mm"})
    preview = tools.preview({"mark": picked["mark"], "expected_old_mm": picked["driver"]["value_mm"]})
    if preview["status"] != "candidate":
        raise RuntimeError(preview)
    write_json(output / "receipt.json", {"inspection": picked, "preview": preview})
    return preview


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    print(json.dumps(demo(parser.parse_args().output), indent=2, ensure_ascii=False))
