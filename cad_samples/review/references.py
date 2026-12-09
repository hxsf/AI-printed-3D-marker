"""Map snapshot references to elements of the archived BREP."""

from ..model import describe


def indexed_reference(entry, element, identity, kind, ordinal):
    element_id = f"{kind}-{ordinal:04d}"
    expected = {**identity, "kind": kind, "element_id": element_id}
    if (
        entry["ordinal"] != ordinal
        or entry["element_id"] != element_id
        or entry["reference"] != expected
        or entry["description"] != describe(element, kind)
    ):
        raise ValueError("Geometry index does not match the stored BREP")
    return expected


def lookup_ordinal(reference, identity, kind, entries, elements):
    if not isinstance(reference, dict):
        raise ValueError("Geometry reference must be an object")
    if any(reference.get(key) != value for key, value in identity.items()):
        raise ValueError("Reference version mismatch; explicit remapping is required")
    if reference.get("kind") != kind:
        raise ValueError(f"Expected a CAD {kind} reference")
    for ordinal, (entry, element) in enumerate(zip(entries, elements), 1):
        if entry["element_id"] == reference.get("element_id"):
            if indexed_reference(entry, element, identity, kind, ordinal) == reference:
                return ordinal
            break
    raise ValueError("Unknown or malformed geometry reference")


def lookup_element(reference, identity, index, shape):
    kind = reference.get("kind")
    if kind == "face":
        collection, elements = "faces", shape.Faces()
    elif kind == "edge":
        collection, elements = "edges", shape.Edges()
    else:
        raise ValueError("Expected a CAD face or edge reference")
    ordinal = lookup_ordinal(reference, identity, kind, index[collection], elements)
    return elements[ordinal - 1]
