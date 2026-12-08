# API contract fixtures

These tetrahedra are synthetic test data, not the CAD sample from issue #2.
They exercise HTTP upload/download, version identity, annotations and immutable
bytes. They do not establish CAD provenance, topology matching, dimensional
accuracy, watertight manufacturing geometry, or printability.

Reproduce the checked-in ASCII STL files with Python's standard library:

```sh
python3 fixtures/contract/tetrahedron.py 10 fixtures/contract/tetrahedron-v1.stl
python3 fixtures/contract/tetrahedron.py 20 fixtures/contract/tetrahedron-v2.stl
```

The fake Agent stores this source and the `edge_mm` and `fixture_only` parameters
with every preview. Both variants intentionally use the same local reference
labels (`part/tetrahedron`, `face/base`, `edge/x_axis`); a preview ID is required
to distinguish them. These labels are test-only, not stable CAD entity IDs.

`fake-agent --api URL --attempt ID --variant v1 --wait-stdin` stages the selected
fixture in the API-allocated attempt workspace, prints `READY`, and blocks until
one line arrives on stdin. This deterministic gate lets the test submit an old
attempt after a replacement has already succeeded. It then prints a JSON object
with `status` and `body`, and exits 0 on acceptance, 2 on HTTP rejection, or 1 on
a driver error. Omitting `--wait-stdin` submits immediately; the default variant
is `v1`. The driver communicates with API state only through HTTP.
