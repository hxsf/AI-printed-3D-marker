# Archived CAD snapshot fixtures

These files are exact copies of `artifacts/cad-sample/a-countersink`,
`artifacts/cad-sample/b-counterbore`, and `artifacts/cad-sample/source` from
[PR #6](https://github.com/hxsf/AI-printed-3D-marker/pull/6), commit
[`0a31123fa74c23202051e2809b6166e795d484ad`](https://github.com/hxsf/AI-printed-3D-marker/commit/0a31123fa74c23202051e2809b6166e795d484ad).
The manifests, geometry indexes, model files, references, sections, and archived
source are retained byte-for-byte. The original `../source` dependency therefore
continues to resolve within this fixture directory.

- `a-countersink`: the CAD fan-seat sample with a conical recess at `(18, 18) mm`.
- `b-counterbore`: the same sample with a cylindrical counterbore at that hole;
  its manifest explicitly names the A snapshot as its base.
- `source`: the archived Python package, requirements, and source inventory used
  by both snapshots. This is fixture data; the fake Agent does not execute it.

The Rust fake Agent submits these complete bundles over HTTP. Standard HTTP
tests verify artifact hashes, bundle completeness, identity binding, reference
resolution, format structure, and immutable downloads. They require no CadQuery
installation and do not build or execute CAD geometry. Passing those tests does
not establish CAD semantic correctness, manufacturing suitability, browser
rendering, or equivalence of differently generated geometry. The original CAD
validation scope and evidence remain in PR #6.

Each snapshot manifest records all ten artifact byte lengths and SHA-256 hashes.
`source/inventory.json` records the seven source-file lengths and hashes; the
source aggregate hash is SHA-256 of Python's
`json.dumps(inventory, sort_keys=True).encode()` representation, as in the pinned
generator. The inventory file itself is preserved and included with uploads.
`.gitattributes` disables text conversion for all fixture files so Git cannot
silently change their manifest-bound bytes.
