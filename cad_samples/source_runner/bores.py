"""Resolve selected through-bore walls and rims within a single reopened BREP."""
from math import dist, pi


def bind_bores(shape, index, cutters):
    # Use the same indexed shape, never the face numbers of a different export.
    edges = shape.Edges()
    for face, row in zip(shape.Faces(), index["faces"], strict=True):
        if face.geomType() != "CYLINDER":
            continue
        box = face.BoundingBox()
        xy = [(box.xmin + box.xmax) / 2, (box.ymin + box.ymax) / 2]
        matches = [c for c in cutters if dist(c["xy_mm"], xy) < 1e-6]
        if len(matches) != 1:
            continue
        cutter = matches[0]
        r = cutter["radius_mm"]
        rims = [e for e in face.Edges() if e.geomType() == "CIRCLE" and e.IsClosed()]
        if (len(rims) != 2 or any(abs(e.radius() - r) > 1e-6 for e in rims)
                or abs(box.xlen - 2*r) > 1e-6 or abs(box.ylen - 2*r) > 1e-6
                or abs(face.Area() - 2*pi*r*box.zlen) > 1e-5
                or face.normalAt((xy[0] + r, xy[1], (box.zmin + box.zmax)/2)).x > -0.999999):
            continue
        bore = dict(cutter, z_mm=[box.zmin, box.zmax])
        row["native_bore"] = bore
        for edge, item in zip(edges, index["edges"], strict=True):
            if any(edge.isSame(rim) for rim in rims):
                item["native_bore"] = bore
