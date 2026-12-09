# CAD artifact browser check

This is a test-only consumer, not the product workbench. It loads the generated
GLBs with Three.js, validates them with Khronos glTF Validator, raycasts actual
hole faces and a rim edge, verifies versioned references and CAD-aligned removed
geometry, then performs a real pointer drag and face click in Chromium.

From the repository root (after generating a pair):

```sh
npm ci --prefix tests/browser
python -m pip install playwright==1.62.0
python tests/browser_smoke.py /tmp/cad-pair --output /tmp/cad-browser-check
```

The script uses `chromium` or `google-chrome` from PATH; alternatively pass
`--chromium /path/to/chromium`. If neither is installed, install Playwright's
browser with `python -m playwright install chromium` and omit `--chromium`.
It serves only the test files and supplied sample directory on an ephemeral
loopback port, closes the server afterward, and writes `pair.png` and
`browser-report.json` to the output directory. Dependencies stay under
`tests/browser/node_modules` (ignored by Git).

This validates a browser loader, rendering, camera controls and picking. It does
not validate the future product UI, API transport, persistence, or printing.
