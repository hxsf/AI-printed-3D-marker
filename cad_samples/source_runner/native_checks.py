"""Shared checks for native files and recomputation inside the FreeCAD subprocess."""
from hashlib import sha256


def checked(path, expected):
    if path.is_symlink() or not path.is_file() or sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError("Untrusted FreeCAD document")
    return str(path.resolve())


def recompute(doc):
    doc.recompute()
    if any(not obj.isValid() for obj in doc.Objects):
        raise ValueError("Invalid FreeCAD object")
