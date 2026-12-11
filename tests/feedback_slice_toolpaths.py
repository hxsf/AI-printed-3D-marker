#!/usr/bin/env python3
"""Read-only support-role analysis of explicitly supplied public blind-hole G-code.

No slicer, CAD, network, printer, or credentials. Only supplied G-code and the
public synthetic radius/height profile are read. E denotes commanded filament
travel, not material volume or a physical support/removability measurement.
"""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
import math
from pathlib import Path
from zipfile import ZipFile
import re

# Parser and clipping adapted from the authorized public synthetic-coupon analyzer.
# Original SHA-256: aa04a118d2662e13c48ea37ad0619e980b73995c1d2d0f9fd6124f0821793ab2
EPS = 1e-9
ARC_ERROR = .001
NUM = r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)'
WORD = re.compile(r'([A-Z])\s*(' + NUM + r')')
MODEL = {'Inner wall', 'Outer wall', 'Overhang wall', 'Sparse infill',
         'Floating vertical shell', 'Internal solid infill', 'Top surface',
         'Bottom surface', 'Ironing', 'Bridge', 'Gap infill'}


def category(feature, wipe=False, flush=False):
    if flush:
        return 'purge_flush'
    if wipe:
        return 'wipe'
    if feature.startswith('Support'):
        return 'support'
    if feature in {'Brim', 'Skirt'}:
        return 'brim_or_skirt'
    if feature in {'Prime tower', 'Flush'}:
        return 'purge_or_prime_tower'
    if feature in MODEL:
        return 'model'
    return 'custom' if feature == 'Custom' else 'unknown'


def parameters(text):
    words = {}
    for match in WORD.finditer(text):
        if match[1] in words:
            raise ValueError('Duplicate motion word: ' + text)
        words[match[1]] = float(match[2])
    remaining = WORD.sub('', text).strip()
    if remaining:
        raise ValueError('Unsupported motion arguments: ' + text)
    return words


def arc(start, end, words, clockwise, absolute_center):
    x, y = start[:2]
    cx = words.get('I', x) if absolute_center else x + words.get('I', 0)
    cy = words.get('J', y) if absolute_center else y + words.get('J', 0)
    if 'R' in words:
        dx, dy = end[0]-x, end[1]-y
        chord = math.hypot(dx, dy); radius = abs(words['R'])
        if not chord or chord > 2*radius + .002 or 'I' in words or 'J' in words:
            raise ValueError('Invalid radius arc')
        offset = math.sqrt(max(0, radius*radius - chord*chord/4))
        offset *= 1 if clockwise == (words['R'] < 0) else -1
        cx, cy = x+dx/2-dy*offset/chord, y+dy/2+dx*offset/chord
    radius = math.hypot(x-cx, y-cy)
    mismatch = abs(radius-math.hypot(end[0]-cx, end[1]-cy))
    if not radius or mismatch > max(.02, radius*.001) or 'K' in words:
        raise ValueError('Arc center/endpoints inconsistent')
    t0, t1 = math.atan2(y-cy,x-cx), math.atan2(end[1]-cy,end[0]-cx)
    sweep = ((t0-t1) if clockwise else (t1-t0)) % math.tau
    turns = words.get('P',1)
    if turns != int(turns) or not 1 <= turns <= 32:
        raise ValueError('Unsupported arc turns')
    sweep = ((sweep or math.tau)+(turns-1)*math.tau)*(-1 if clockwise else 1)
    step = min(math.pi/12, 2*math.acos(max(-1,1-ARC_ERROR/radius)))
    count = math.ceil(abs(sweep)/step)
    if count > 100000:
        raise ValueError('Arc subdivision too large')
    points = [start]
    for i in range(1,count):
        f=i/count;theta=t0+sweep*f
        points.append((cx+radius*math.cos(theta),cy+radius*math.sin(theta),start[2]+(end[2]-start[2])*f))
    return points+[end], mismatch


def parse(source):
    if not re.search(r'^; BambuStudio ',source[:300],re.M):
        raise ValueError('Expected official BambuStudio G-code header')
    pos=(0.,0.,0.);e=0.;absolute=True;e_absolute=True;absolute_center=False;plane='G17'
    feature='Unknown';layer=0;z=None;height=None;width=None;layer_pending=False
    wipe=False;flush=False;ended=False;rows=[];layers=[];e_only=Counter();arc_count=0
    unlayered_positive=0;arc_mismatch=0.
    for number,raw in enumerate(source.splitlines(),1):
        code,_,comment=raw.partition(';');code=code.strip();comment=comment.strip()
        try:
            if not code:
                if comment in {'CHANGE_LAYER','LAYER_CHANGE'}:
                    if layer_pending:raise ValueError('Previous layer lacks height')
                    layer_pending=True;feature='Unknown'
                m=re.fullmatch(r'(?:Z_HEIGHT:|Z:)\s*('+NUM+r')',comment)
                if m and layer_pending:
                    current=float(m[1])
                    if layers and current <= layers[-1]:raise ValueError('Non-increasing layer Z')
                    z=current;layers.append(z);layer+=1;layer_pending=False
                if comment.startswith('LAYER_HEIGHT:'):height=float(comment.split(':',1)[1])
                if comment.startswith('LINE_WIDTH:'):width=float(comment.split(':',1)[1])
                if comment.startswith('FEATURE:'):feature=comment.split(':',1)[1].strip()
                if comment.startswith('TYPE:'):feature=comment.split(':',1)[1].strip()
                if comment=='WIPE_START':wipe=True
                if comment=='WIPE_END':wipe=False
                if comment=='FLUSH_START':flush=True
                if comment=='FLUSH_END':flush=False
                if comment=='EXECUTABLE_BLOCK_END':ended=True;break
            match=re.match(r'^([GM]\d+(?:\.\d+)?)\b',code)
            if not match:continue
            command=match[1]
            if command=='G20':raise ValueError('Inch mode unsupported')
            if command=='G90':absolute=True;continue
            if command=='G91':absolute=False;continue
            if command=='M82':e_absolute=True;continue
            if command=='M83':e_absolute=False;continue
            if command=='G90.1':absolute_center=True;continue
            if command=='G91.1':absolute_center=False;continue
            if command in {'G17','G18','G19'}:plane=command;continue
            if command not in {'G0','G1','G2','G3','G92'}:continue
            words=parameters(code[match.end():].strip())
            if command=='G92':
                if layer and any(k in words for k in 'XYZ'):raise ValueError('Layered XYZ origin reset')
                pos=tuple(words.get(k,pos[i]) for i,k in enumerate('XYZ'));e=words.get('E',e);continue
            end=tuple(pos[i] if k not in words else words[k] if absolute else pos[i]+words[k] for i,k in enumerate('XYZ'))
            next_e=e if 'E' not in words else words['E'] if e_absolute and absolute else e+words['E']
            de=next_e-e;e=next_e
            moving=end[:2]!=pos[:2] or command in {'G2','G3'}
            kind=category(feature,wipe,flush)
            if layer and not moving and de>EPS:e_only[kind]+=de
            if moving and layer and z is not None:
                if command in {'G2','G3'}:
                    if plane!='G17':raise ValueError('Non-XY layered arc')
                    points,mismatch=arc(pos,end,words,command=='G2',absolute_center)
                    arc_count+=1;arc_mismatch=max(arc_mismatch,mismatch)
                else:points=[pos,end]
                if de>EPS and kind in {'model','support','brim_or_skirt'} and abs(pos[2]-end[2])>1e-6:
                    raise ValueError('Non-planar deposition requires an explicit 3D cavity intersection')
                if de>EPS and kind in {'model','support','brim_or_skirt'} and (height is None or width is None):
                    raise ValueError('Deposition lacks layer-height/line-width metadata')
                for a,b in zip(points,points[1:]):
                    length=math.hypot(b[0]-a[0],b[1]-a[1])
                    if length<=EPS:continue
                    rows.append({'line':number,'command':command,'layer':layer,'layer_z_mm':z,
                                 'layer_height_mm':height,'line_width_mm':width,'feature':feature,'category':kind,
                                 'from':a,'to':b,'length_mm':length,'delta_e_mm':de/(len(points)-1),
                                 'raw':raw})
            elif moving and de>EPS:unlayered_positive+=1
            pos=end
        except (ValueError,TypeError) as error:
            raise ValueError(f'G-code line {number}: {error}') from error
    if not ended or not layers or layer_pending:raise ValueError('Incomplete executable G-code/layers')
    return rows,{'layer_count':len(layers),'layer_z_mm':layers,'arc_commands':arc_count,
                 'arc_max_endpoint_radius_mismatch_mm':arc_mismatch,
                 'positive_E_only_mm_excluded_by_category':dict(e_only),
                 'unlayered_positive_XY_commands_excluded':unlayered_positive}


def radius_at(profile,z):
    """Profile cavity is open below the final depth; the cap plane is solid."""
    if z<0 or z>=max(point[1] for point in profile)-EPS:return 0.
    for (r0,z0),(r1,z1) in zip(profile,profile[1:]):
        if z1>z0 and z0-EPS<=z<z1-EPS:return r0+(r1-r0)*(z-z0)/(z1-z0)
    return 0.


def interval(a,b,center,radius):
    if radius<=EPS:return None
    dx,dy=b[0]-a[0],b[1]-a[1];ox,oy=a[0]-center[0],a[1]-center[1]
    aa=dx*dx+dy*dy;bb=2*(ox*dx+oy*dy);cc=ox*ox+oy*oy-radius*radius
    disc=bb*bb-4*aa*cc
    if not aa or disc<=0:return None
    root=math.sqrt(disc);lo=max(0,(-bb-root)/(2*aa));hi=min(1,(-bb+root)/(2*aa))
    return (lo,hi) if hi-lo>EPS else None


def clip(row,center,radius):
    limits=interval(row['from'],row['to'],center,radius)
    if not limits:return None
    lo,hi=limits;result=dict(row)
    result['from']=[a+(b-a)*lo for a,b in zip(row['from'],row['to'])]
    result['to']=[a+(b-a)*hi for a,b in zip(row['from'],row['to'])]
    result['length_mm']*=hi-lo;result['delta_e_mm']*=hi-lo
    result['clip_radius_mm']=radius;result['clip_fraction']=hi-lo
    return result


def summarize(rows):
    if not rows:return {'commands':0,'length_mm':0.,'positive_E_mm':0.,'first_layer':None,'last_layer':None,'by_layer':[]}
    groups=defaultdict(list)
    for row in rows:groups[(row['layer'],row['layer_z_mm'],row['feature'])].append(row)
    by_layer=[]
    for (layer,z,feature),group in sorted(groups.items()):
        by_layer.append({'layer':layer,'layer_z_mm':z,'feature':feature,
                         'commands':len({r['line'] for r in group}),
                         'length_mm':sum(r['length_mm'] for r in group),
                         'positive_E_mm':sum(max(0,r['delta_e_mm']) for r in group),
                         'actual_z_min_mm':min(min(r['from'][2],r['to'][2]) for r in group),
                         'actual_z_max_mm':max(max(r['from'][2],r['to'][2]) for r in group),
                         'line_numbers':sorted({r['line'] for r in group})})
    return {'commands':len({r['line'] for r in rows}),
            'length_mm':sum(r['length_mm'] for r in rows),
            'positive_E_mm':sum(max(0,r['delta_e_mm']) for r in rows),
            'first_layer':min(r['layer'] for r in rows),'last_layer':max(r['layer'] for r in rows),
            'min_actual_z_mm':min(min(r['from'][2],r['to'][2]) for r in rows),
            'max_actual_z_mm':max(max(r['from'][2],r['to'][2]) for r in rows),
            'by_layer':by_layer,'first_example':min(rows,key=lambda r:r['line']),
            'last_example':max(rows,key=lambda r:r['line'])}



def resolve(directory, value):
    path = Path(value)
    return path.resolve() if path.is_absolute() else (directory / path).resolve()


def checked_profile(case):
    center = case['center_mm']
    profile = case['profile_radius_z_mm']
    if len(center) != 2 or not all(math.isfinite(v) for v in center):
        raise ValueError('center_mm must contain two finite coordinates')
    if case.get('orientation', 'upright') != 'upright':
        raise ValueError('This coupon analysis only supports explicitly upright geometry')
    if not isinstance(profile, list) or len(profile) < 3:
        raise ValueError('A supplied radial cavity profile is required')
    if any(len(point) != 2 or not all(math.isfinite(v) and v >= 0 for v in point) for point in profile):
        raise ValueError('Cavity profile must contain nonnegative finite radius/Z pairs')
    if profile[0][1] != 0 or profile[-1][0] != 0:
        raise ValueError('Expected a bed-opening blind-hole profile ending at zero radius')
    if any(b[1] < a[1] for a, b in zip(profile, profile[1:])):
        raise ValueError('Cavity profile Z must not decrease')
    if max(point[1] for point in profile) <= 0:
        raise ValueError('Cavity depth must be positive')
    return center, profile


def support_report(rows):
    support = [row for row in rows if row['category'] == 'support']
    return {
        'all_support': summarize(support),
        'by_exact_role': {role: summarize([row for row in support if row['feature'] == role])
                          for role in sorted({row['feature'] for row in support})},
        'first_layer_support': summarize([row for row in support if row['layer'] == 1]),
        'elevated_support': summarize([row for row in support if row['layer'] > 1]),
        'support_interface': summarize([row for row in support if 'interface' in row['feature'].lower()]),
        'positive_other_categories': {
            kind: summarize([row for row in rows if row['category'] == kind])
            for kind in sorted({row['category'] for row in rows} - {'support'})
        },
    }


def analyze_case(case, directory, fingerprints):
    center, profile = checked_profile(case)
    path = resolve(directory, case['gcode'])
    raw = path.read_bytes()
    digest = sha256(raw).hexdigest()
    fingerprints[path] = digest
    if 'gcode_sha256' in case and digest != case['gcode_sha256']:
        raise ValueError(f"{case['case_id']}: supplied G-code digest does not match")
    archive_check = None
    if 'sliced_3mf' in case:
        archive_path = resolve(directory, case['sliced_3mf'])
        fingerprints[archive_path] = sha256(archive_path.read_bytes()).hexdigest()
        member = case.get('archive_entry', f"Metadata/plate_{case['plate']}.gcode")
        with ZipFile(archive_path) as archive:
            if archive.read(member) != raw:
                raise ValueError(f"{case['case_id']}: G-code differs from supplied 3MF entry")
        archive_check = {'path': str(archive_path), 'sha256': fingerprints[archive_path],
                         'entry': member, 'entry_identical': True}
    rows, metadata = parse(raw.decode('utf-8'))
    positive = [row for row in rows if row['delta_e_mm'] > 1e-6]
    cap = max(point[1] for point in profile)
    outer_radius = max(point[0] for point in profile) + .08

    def clipped(collection, radius):
        return [part for row in collection if (part := clip(row, center, radius(row)))]

    region_functions = {
        'actual_cavity_at_nozzle_z': lambda row: radius_at(profile, row['from'][2]),
        'actual_cavity_at_layer_midplane': lambda row: radius_at(
            profile, row['layer_z_mm'] - (row['layer_height_mm'] or 0) / 2),
        'diagnostic_outer_disk': lambda row: outer_radius,
    }
    regions = {name: support_report(clipped(positive, radius))
               for name, radius in region_functions.items()}
    actual = regions['actual_cavity_at_nozzle_z']
    fixed_positive = clipped(positive, lambda row: outer_radius)
    fixed_travel = clipped([row for row in rows if row['delta_e_mm'] <= 1e-6], lambda row: outer_radius)
    model = [row for row in positive if row['category'] == 'model']
    if not model:
        raise ValueError(f"{case['case_id']}: no positive model-role XY deposition")
    model_x = [point[0] for row in model for point in (row['from'], row['to'])]
    model_y = [point[1] for row in model for point in (row['from'], row['to'])]
    model_bbox = [min(model_x), min(model_y), max(model_x), max(model_y)]
    observed_center = [(model_bbox[0] + model_bbox[2]) / 2, (model_bbox[1] + model_bbox[3]) / 2]
    if max(abs(observed_center[i] - center[i]) for i in (0, 1)) > .5:
        raise ValueError(f"{case['case_id']}: model toolpath bbox center {observed_center} "
                         f"does not match supplied coupon center {center}; check plate coordinates")
    central_model = clipped(model, lambda row: .25)
    cap_model = clipped([row for row in model if row['layer_z_mm'] >= cap - .6],
                        lambda row: outer_radius)
    warnings = []
    if any(row['category'] == 'unknown' for row in fixed_positive):
        warnings.append('Unknown positive-E roles occur inside the diagnostic disk; inspect exact lines.')
    if any(row['category'] == 'custom' for row in fixed_positive):
        warnings.append('Custom positive-E roles occur inside the diagnostic disk and are not counted as support.')
    return {
        'case_id': case['case_id'], 'variant': case.get('variant'), 'plate': case['plate'],
        'bindings_supplied_by_api_test': case.get('bindings', {}),
        'binding_limit': 'API identifiers are carried from the supplied spec; this analyzer does not query API or reconstruct CAD.',
        'gcode_path': str(path), 'gcode_sha256': digest, 'archive_check': archive_check,
        'center_mm': center, 'cavity_profile_radius_z_mm': profile, 'geometric_cap_z_mm': cap,
        'diagnostic_disk_radius_mm': outer_radius, 'model_toolpath_bbox_mm': model_bbox,
        'model_toolpath_center_checked': True, 'parser_full_plate': metadata,
        'whole_plate_positive_XY_commands_by_exact_role': dict(Counter(
            feature for _, feature in {(row['line'], row['feature']) for row in positive})),
        'support_regions': regions,
        'observed': {
            'positive_support_inside_actual_cavity': actual['all_support']['commands'] > 0,
            'elevated_positive_support_inside_actual_cavity': actual['elevated_support']['commands'] > 0,
            'positive_support_interface_inside_actual_cavity': actual['support_interface']['commands'] > 0,
            'assertion_scope': 'Observed commanded centerline deposition in this supplied plate only; no required expected result.'
        },
        'model_closure': {
            'central_disk_radius_0_25_mm': summarize(central_model),
            'cap_neighborhood': summarize(cap_model),
            'definition': 'Positive model roles only, separate from support; cap neighborhood begins at cap Z minus 0.6 mm.'
        },
        'excluded_nonpositive_E_XY_in_diagnostic_disk': {
            'commands': len({row['line'] for row in fixed_travel}),
            'length_mm': sum(row['length_mm'] for row in fixed_travel),
            'counted_as_support': False,
        },
        'warnings': warnings,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--spec', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    spec_path = args.spec.resolve()
    raw = spec_path.read_bytes()
    spec = json.loads(raw)
    if spec.get('schema') != 'public-hole-feedback-analysis-input/v1':
        raise ValueError('Expected public-hole-feedback-analysis-input/v1 spec')
    cases = spec['cases']
    if not cases or len({case['case_id'] for case in cases}) != len(cases):
        raise ValueError('Cases must have unique case_id values')
    fingerprints = {spec_path: sha256(raw).hexdigest()}
    reports = [analyze_case(case, spec_path.parent, fingerprints) for case in cases]
    by_id = {report['case_id']: report for report in reports}
    comparisons = []
    for requested in spec.get('comparisons', []):
        a, b = by_id[requested['baseline']], by_id[requested['candidate']]
        stats = [report['support_regions']['actual_cavity_at_nozzle_z'] for report in (a, b)]
        comparisons.append({
            **requested,
            'baseline_support_commands': stats[0]['all_support']['commands'],
            'candidate_support_commands': stats[1]['all_support']['commands'],
            'baseline_support_interface_commands': stats[0]['support_interface']['commands'],
            'candidate_support_interface_commands': stats[1]['support_interface']['commands'],
            'support_command_delta_candidate_minus_baseline':
                stats[1]['all_support']['commands'] - stats[0]['all_support']['commands'],
            'support_E_delta_candidate_minus_baseline_mm':
                stats[1]['all_support']['positive_E_mm'] - stats[0]['all_support']['positive_E_mm'],
            'interpretation': 'Descriptive comparison only; consult supplied slice configuration and placement bindings.'
        })
    for path, digest in fingerprints.items():
        if sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f'Input changed during analysis: {path}')
    result = {
        'schema': 'public-hole-feedback-gcode-analysis/v1',
        'scope': spec.get('scope', 'Public 16x16 blind-hole coupons only'),
        'spec_sha256': fingerprints[spec_path],
        'analysis_script_sha256': sha256(Path(__file__).read_bytes()).hexdigest(),
        'parser_provenance': {
            'source': 'standalone synthetic-coupon parser in tests/feedback_slice_toolpaths.py',
            'original_sha256': 'aa04a118d2662e13c48ea37ad0619e980b73995c1d2d0f9fd6124f0821793ab2',
            'changes': 'Explicit case/spec/archive binding, coordinate sanity check, and rejection of non-planar deposition.'
        },
        'method': {
            'extrusion': 'Only XY motion with delta E > 1e-6 mm. E-only recovery excluded.',
            'roles': 'Exact FEATURE/TYPE roles. Support/interface separate from model, travel, Brim/Skirt, purge/prime tower, Custom and wipe.',
            'region': 'Analytic segment-circle intersection at given coupon center, clipped by supplied radial cavity at actual nozzle Z; cap plane excluded.',
            'alternative_region': 'Layer-midplane radius reported separately; outer diagnostic disk is not itself a cavity claim.',
            'arcs': 'G17 G2/G3 subdivided to nominal 0.001 mm sagitta; reported E portions are proportional subdivisions.',
            'evidence': 'By-role/layer line numbers, exact first/last source commands and input SHA-256 retained.'
        },
        'cases': reports, 'comparisons': comparisons,
        'inputs_unchanged': True,
        'input_sha256': {str(path): digest for path, digest in fingerprints.items()},
        'limitations': [
            'Commanded toolpath centerlines, not extruded bead volume or a physical print/removability test.',
            'Profiles and API bindings are supplied evidence; no CAD reconstruction or source-to-G-code semantic proof occurs here.',
            'First-layer support footing is separated from elevated support and interface.',
            'Only these public synthetic coupons; no private project model is read or inferred.',
            'No slicer, CAD, network, model API or printer is invoked by this analysis.',
        ],
    }
    output = args.output.resolve()
    if output in fingerprints:
        raise ValueError('Output must not overwrite an input')
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + '.tmp')
    temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + '\n')
    temporary.replace(output)
    print(json.dumps({'output': str(output), 'cases': [
        {'case_id': case['case_id'], **case['observed']} for case in reports
    ]}, ensure_ascii=False))


if __name__ == '__main__':
    main()
