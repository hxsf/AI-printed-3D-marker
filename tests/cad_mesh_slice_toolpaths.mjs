// Inspect the actual G-code with the workbench parser, without changing it.
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync, readdirSync } from 'node:fs';
import { resolve } from 'node:path';
import { parseToolpath } from '../web/src/slice/gcode.ts';

const output = resolve(process.argv[2]);
const read = (...parts) => readFileSync(resolve(output, ...parts), 'utf8');
const readJson = (...parts) => JSON.parse(read(...parts));
const cx = 165;
const cy = 160;
const holeXs = Array.from({ length: 16 }, (_, i) => cx - 90 + 12 * i);
const holeYs = [-70, -61, -47, -37, -21, -10, 10, 21, 37, 47, 61, 70].map(y => cy + y);
const tau = 2 * Math.PI;
const dirs = Array.from({ length: 720 }, (_, i) => [Math.cos(i * tau / 720), Math.sin(i * tau / 720)]);
const aperture = 2.6;
const depth = 5.0;

function distanceToSegment(x, y, x0, y0, x1, y1) {
  const dx = x1 - x0, dy = y1 - y0;
  const fraction = ((x - x0) * dx + (y - y0) * dy) / (dx * dx + dy * dy);
  const t = Math.max(0, Math.min(1, fraction || 0));
  return Math.hypot(x0 + dx * t - x, y0 + dy * t - y);
}

function angularInterval(list, a, b) {
  let delta = (b - a + 3 * Math.PI) % tau - Math.PI;
  if (delta < 0) {
    a += delta;
    delta = -delta;
  }
  const start = (a + 2 * tau) % tau;
  const end = start + delta;
  list.push([start, Math.min(end, tau)]);
  if (end > tau) list.push([0, end - tau]);
}

function angularCoverage(intervals) {
  intervals.sort((a, b) => a[0] - b[0]);
  let end = 0, covered = 0;
  for (const [lo, hi] of intervals) {
    if (hi > end) {
      covered += hi - Math.max(end, lo);
      end = hi;
    }
  }
  return covered * 360 / tau;
}

function boundaryDistance(x, y) {
  const a = Math.abs(x - cx) - 102;
  const b = Math.abs(y - cy) - 74;
  return Math.hypot(Math.max(a, 0), Math.max(b, 0)) + Math.min(Math.max(a, b), 0) - 8;
}

function analyze(folder) {
  const path = parseToolpath(read(folder, 'plate_1.gcode'));
  const layers = [];
  for (const [index, layer] of path.layers.entries()) {
    const intervals = Array.from({ length: 192 }, () => []);
    const wallRadius = Array(192).fill(Infinity);
    const shell = [];
    const bbox = [Infinity, Infinity, -Infinity, -Infinity];
    let minimumCenterClearance = Infinity;
    for (const [role, vertices] of Object.entries(path.positions)) {
      const begin = index ? path.layers[index - 1].end[role] * 3 : 0;
      for (let i = begin; i < layer.end[role] * 3; i += 6) {
        const x0 = vertices[i], y0 = vertices[i + 1], x1 = vertices[i + 3], y1 = vertices[i + 4];
        if (role === 'wall' && Math.max(boundaryDistance(x0, y0), boundaryDistance(x1, y1)) >= -.55) {
          bbox[0] = Math.min(bbox[0], x0, x1);
          bbox[1] = Math.min(bbox[1], y0, y1);
          bbox[2] = Math.max(bbox[2], x0, x1);
          bbox[3] = Math.max(bbox[3], y0, y1);
          shell.push([x0 - cx, y0 - cy, x1 - x0, y1 - y0]);
        }
        if (layer.z > depth) continue;
        const lowerX = Math.max(0, Math.ceil((Math.min(x0, x1) - 4 - holeXs[0]) / 12));
        const upperX = Math.min(15, Math.floor((Math.max(x0, x1) + 4 - holeXs[0]) / 12));
        const lowerY = Math.min(y0, y1) - 4, upperY = Math.max(y0, y1) + 4;
        for (let ix = lowerX; ix <= upperX; ix++) {
          const x = holeXs[ix];
          for (let iy = 0; iy < holeYs.length; iy++) {
            const y = holeYs[iy];
            if (y < lowerY || y > upperY) continue;
            const distance = distanceToSegment(x, y, x0, y0, x1, y1);
            minimumCenterClearance = Math.min(minimumCenterClearance, distance);
            if (role !== 'wall') continue;
            const r0 = Math.hypot(x0 - x, y0 - y), r1 = Math.hypot(x1 - x, y1 - y);
            // Hole-facing wall centerline, separated from the next wall track near 3.2 mm.
            if (Math.min(r0, r1) < 2.55 || Math.max(r0, r1) > 3.14) continue;
            const hole = ix * holeYs.length + iy;
            wallRadius[hole] = Math.min(wallRadius[hole], distance);
            angularInterval(intervals[hole], Math.atan2(y0 - y, x0 - x), Math.atan2(y1 - y, x1 - x));
          }
        }
      }
    }

    const radii = dirs.map(([dx, dy]) => {
      let outside = 0;
      for (const [x, y, vx, vy] of shell) {
        const cross = dx * vy - dy * vx;
        if (Math.abs(cross) < 1e-10) continue;
        const t = (x * dy - y * dx) / cross;
        if (t < 0 || t > 1) continue;
        outside = Math.max(outside, (x * vy - y * vx) / cross);
      }
      return outside;
    });
    const holeCoverage = layer.z <= depth ? intervals.map(angularCoverage) : [];
    layers.push({ z: layer.z, bbox, radii, holeCoverage, wallRadius, minimumCenterClearance });
  }
  const floor = layers.filter(layer => layer.z <= depth);
  const min = (array) => Math.min(...array);
  const counts = floor.map(layer => layer.holeCoverage.filter(deg => deg >= 350).length);
  const summary = { layer_count: path.layers.length, floor_layers: floor.length, min_hole_tracks_per_layer: min(counts),
                    minimum_hole_angular_coverage_deg: min(floor.flatMap(layer => layer.holeCoverage)),
                    minimum_extrusion_centerline_clearance_mm: min(floor.map(layer => layer.minimumCenterClearance)),
                    minimum_hole_wall_diameter_centerline_mm: 2 * min(floor.flatMap(layer => layer.wallRadius)),
                    no_centerline_inside_nominal_aperture: floor.every(layer => layer.minimumCenterClearance >= aperture),
                    wall_segments: path.positions.wall.length / 6, support_segments: path.positions.support.length / 6,
                    z_2_6_outer_bbox_mm: layers.find(layer => layer.z === 2.6).bbox,
                    first_layer_outer_bbox_mm: layers[0].bbox };
  return { summary, layers };
}

function compare(a, b) {
  if (a.layers.length !== b.layers.length) throw Error('Different layer count');
  let outer = 0, bbox = 0, holeRadius = 0, rays = 0;
  for (const [index, first] of a.layers.entries()) {
    const second = b.layers[index];
    if (first.z !== second.z) throw Error('Different layer Z');
    for (let i = 0; i < dirs.length; i++) {
      if (!first.radii[i] || !second.radii[i]) continue; // Exclude rays through seam gaps.
      rays++;
      outer = Math.max(outer, Math.abs(first.radii[i] - second.radii[i]));
    }
    for (let j = 0; j < 4; j++) bbox = Math.max(bbox, Math.abs(first.bbox[j] - second.bbox[j]));
    if (first.z <= depth) for (let j = 0; j < 192; j++) {
      holeRadius = Math.max(holeRadius, Math.abs(first.wallRadius[j] - second.wallRadius[j]));
    }
  }
  return { max_hole_wall_centerline_diameter_delta_mm: 2 * holeRadius,
           max_outer_bbox_coordinate_delta_mm: bbox, max_outer_shell_radial_delta_mm: outer,
           paired_outer_rays: rays, attempted_outer_rays: dirs.length * a.layers.length };
}

const results = {};
for (const name of readdirSync(output).filter(name => /^(candidate|baseline)-(api|direct|captured)(-[123])?$/.test(name))) {
  results[name] = analyze(name);
  const plate = readJson(name, 'observations.json').plates[0];
  results[name].summary.estimated_seconds = plate.estimated_seconds.value;
  results[name].summary.filament_g = plate.total_filament_g.value;
  results[name].summary.support_g = plate.support_filament_g.value;
  results[name].summary.support_used = plate.support_used;
}
const pairs = [
  ['candidate-api', 'candidate-direct'], ['baseline-direct', 'candidate-direct'],
  ['candidate-api', 'candidate-captured-1'], ['candidate-api', 'candidate-captured-2'],
  ['candidate-api-2', 'candidate-direct'], ['candidate-api', 'candidate-api-2'],
  ...['candidate-direct', 'baseline-direct'].flatMap(name => ['-2', '-3'].map(suffix => [name, name + suffix])),
];
const report = { runs: Object.fromEntries(Object.entries(results).map(([name, run]) => [name, run.summary])),
                 comparisons: pairs.filter(pair => pair.every(name => name in results)).map(([a, b]) => ({ a, b, ...compare(results[a], results[b]) })),
                 method: { ApertureRadiusMm: aperture, FloorMaxZMm: depth, minimumAngularCoverageDeg: 350,
                           sampledOuterRaysPerLayer: dirs.length, coordinatesAreExtrusionCenterlines: true } };
writeFileSync(resolve(output, 'toolpath-evidence.json'), JSON.stringify(report, null, 2) + '\n');
console.log(JSON.stringify(report, null, 2));
for (const name of ['baseline-direct', 'candidate-direct', 'candidate-api']) {
  assert.ok(report.runs[name], `${name} needs a completed slice`);
}
for (const [name, run] of Object.entries(report.runs)) {
  assert.ok(run.layer_count === 69 && run.floor_layers === 25 && run.min_hole_tracks_per_layer === 192,
    `${name} did not retain all 192 hole tracks on all 25 floor layers`);
  assert.ok(run.no_centerline_inside_nominal_aperture && !run.support_segments && run.support_used === false,
    `${name} placed extrusion in a nominal hole or emitted support`);
}
