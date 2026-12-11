#!/usr/bin/env python3
"""Install the 02A.3 v0.3.0-rc1 test candidate into an existing v0.1.1 toolbox.

Run from ArcGIS Pro's Python Command Prompt:
    python install_02A3_v0_3.py --toolbox "C:\\path\\to\\SWMM_GIS_Integration.pyt"
Or omit --toolbox to select the .pyt in a file dialog.
Use --check to preview without writing; --self-test runs synthetic helper tests.
Only the existing .pyt and 02A.3 engine are edited. Backups are saved beside the
installation folder. This installer never opens a geodatabase or model file.
The installed engine supports real commits; dry run and backup default to True.
This is a test candidate, not an ArcGIS-validated engineering release.
"""
import argparse
import ast
import hashlib
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

RELEASE = '0.3.0-rc1'
ENGINE = Path('Module_02/Module_02A/populate_hydrology_attributes_v0_2.py')
BASE_BLOBS = ('7f0b002dca2cef151908a6dce31864b07a622423',
              'ae04554789f513c58d9c020319864d848480d371')

# This block is inserted in the existing population engine. It uses only stdlib
# plus the existing engine's numeric/ArcPy helper functions.
HELPERS = r'''
# 02A.3 v0.3 engineering rules: master classification, relative section depth,
# explicit source provenance and reviewable GIS-only elevation exceptions.
import csv


def reference_fc(a, ref, fc):
    candidates = [ref / TARGET[fc] / fc, ref / fc]
    present = [p for p in candidates if a.Exists(str(p))]
    if len(present) != 1:
        raise ValueError(f'Reference {fc}: expected one feature class, found {len(present)}')
    return str(present[0])


def transect_depths(parser, master_inp, base, report):
    """Read authoritative X1/GR elevations; full depth is max minus min."""
    if not master_inp:
        report['transects'] = {'status': 'MASTER_INP_NOT_SUPPLIED'}
        return {}
    if parser is None:
        raise ValueError('Master INP requires the existing Module 01A parser')
    path = Path(master_inp).resolve()
    if path.suffix.lower() != '.inp' or not path.is_file():
        raise ValueError('Select a valid revised master INP for transect data')
    sections = parser['sections'](path)
    opts = {t[0].upper(): t[1].upper() for t, _, _ in sections['OPTIONS'] if len(t) > 1}
    if opts.get('FLOW_UNITS', 'CFS') != 'CFS' or opts.get('LINK_OFFSETS', 'DEPTH') != 'ELEVATION':
        raise ValueError('Revised master INP must use CFS and ELEVATION offsets')
    profiles, counts, invalid, current = {}, {}, {}, None
    for t, _, line in sections['TRANSECTS']:
        kind = t[0].upper()
        if kind == 'X1':
            current = key(t[1]) if len(t) > 1 else None
            if current is None:
                continue
            if current in profiles:
                invalid[current] = 'Duplicate X1'
            profiles[current] = []
            try:
                counts[current] = int(t[2])
            except (IndexError, ValueError):
                invalid[current] = 'Invalid X1 station count'
        elif kind == 'GR' and current is not None:
            try:
                if len(t) < 3 or (len(t) - 1) % 2:
                    raise ValueError('Invalid GR elevation/station pairs')
                vals = [float(x) for x in t[1:]]
                if not all(math.isfinite(x) for x in vals):
                    raise ValueError('Non-finite GR value')
                profiles[current].extend(zip(vals[::2], vals[1::2]))
            except ValueError as exc:
                invalid[current] = str(exc)
    depths_by_name = {}
    for name, pairs in profiles.items():
        if name in invalid:
            continue
        if len(pairs) < 2 or len(pairs) != counts.get(name):
            invalid[name] = 'X1/GR station count mismatch'
            continue
        elev = [y for y, x in pairs]
        d = max(elev) - min(elev)
        if d <= 0:
            invalid[name] = 'Nonpositive section depth'
        else:
            depths_by_name[name] = d
    xs = parser['indexed'](sections['XSECTIONS'])
    by_link, missing = {}, {}
    for k, r in base['Conduits'].items():
        if str(r.get('XSECTION')).upper() != 'IRREGULAR':
            continue
        name = r.get('TRANSECT')
        x = xs.get(r['NAME'].upper(), [])
        if not name or len(x) < 3 or x[1].upper() != 'IRREGULAR' or key(x[2]) != key(name):
            missing[r['NAME']] = 'Master INP/GDB transect assignment mismatch'
        elif key(name) not in depths_by_name:
            missing[r['NAME']] = invalid.get(key(name), 'Transect not found')
        else:
            by_link[k] = depths_by_name[key(name)]
    report['transects'] = {'master_inp': str(path), 'sha256': digest(path),
                           'valid_profiles': len(depths_by_name), 'invalid_profiles': invalid,
                           'resolved_irregular_links': len(by_link), 'unresolved_links': missing}
    return by_link


def section_rise(r, transects):
    shape = str(r.get('XSECTION') or '').upper()
    if shape == 'IRREGULAR':
        return transects.get(key(r['NAME']))
    # GEOM1 is explicit rise for regular input shapes. Catalog-size codes are
    # not physical lengths. Defer these uncommon cases rather than invent a rise.
    if shape in ('HORIZ_ELLIPSE', 'VERT_ELLIPSE', 'ARCH'):
        if num(r.get('GEOM2')) in (None, 0) or (num(r.get('GEOM3')) or 0) > 0:
            return None
    if shape in ('', 'DUMMY', 'STREET', 'STREET_XSECT'):
        return None
    d = num(r.get('GEOM1'))
    return d if d is not None and d > 0 else None


def read_review(path):
    if not path:
        return {}
    records = {}
    with Path(path).open('r', encoding='utf-8-sig', newline='') as stream:
        reader = csv.DictReader(stream)
        required = {'swmm_node_name', 'FINGERPRINT', 'ACTION'}
        if not required.issubset(reader.fieldnames or []):
            raise ValueError('Review CSV is missing required columns')
        for row in reader:
            k = key(row['swmm_node_name'])
            if k in records:
                raise ValueError('Duplicate node in review CSV')
            records[k] = row
    return records


def node_plan(node, g, outgoing, incoming, transects, review, issue):
    """Pure classification-specific plan; no writes. Returns plan and provenance."""
    name, tag = node['NAME'], node['TAG']
    native = num(node['INVERTELEV'])
    if native is None:
        raise ValueError(f'{name}: invalid native invert')
    ie, rim, dep, basis, control = native, None, None, 'NOT_APPLICABLE', None
    surface = False
    if g is None:
        issue('GROUND_UNAVAILABLE', 'DesignPoint', name)
    if tag in ('Storm Manhole', 'Lift Station'):
        rim, basis = g, 'GROUND'
    elif tag in ('Detention Pond', 'Surface Depression'):
        eligible = [r for r in outgoing if r['_type'] == 'Weir' and
                    r['TAG'] in ('Spillway', 'Overland Overflow', 'Street Overflow')]
        if eligible and all(num(r.get('INOFFSET')) is not None for r in eligible):
            link = min(eligible, key=lambda r: (r['INOFFSET'], key(r['NAME'])))
            rim, basis, control = link['INOFFSET'], 'LOWEST_NATIVE_WEIR_CREST', link['NAME']
        else:
            issue('SPILLWAY_CREST_UNAVAILABLE', 'DesignPoint', name)
    elif tag == 'OUTFALL':
        eligible = [r for r in incoming if r['_type'] == 'Conduit' and r['TAG'] == 'Storm Drain']
        if len(eligible) == 1:
            link = eligible[0]
            rise = section_rise(link, transects)
            if rise is not None:
                rim, basis, control = ie + rise, 'INCOMING_SECTION_RISE', link['NAME']
            else:
                issue('OUTFALL_SECTION_RISE_UNAVAILABLE', 'DesignPoint', name, link['NAME'])
        elif len(eligible) > 1:
            issue('OUTFALL_MULTIPLE_PIPES_DEFERRED', 'DesignPoint', name)
        else:
            issue('OUTFALL_NO_STORM_DRAIN', 'DesignPoint', name)
    elif tag == 'Confluence':
        if g is not None and g > ie:
            dep, basis = g - ie, 'GROUND_MINUS_IE'
        elif g is not None:
            eligible = [r for r in outgoing if r['_type'] == 'Conduit' and
                        str(r.get('XSECTION')).upper() == 'IRREGULAR']
            if len(eligible) == 1:
                link = eligible[0]
                dep, control = section_rise(link, transects), link['NAME']
                if dep is not None:
                    basis = 'DOWNSTREAM_TRANSECT_DEPTH'
                else:
                    issue('CONFLUENCE_TRANSECT_UNAVAILABLE', 'DesignPoint', name, control)
            else:
                issue('CONFLUENCE_TRANSECT_AMBIGUOUS' if eligible else
                      'CONFLUENCE_TRANSECT_UNAVAILABLE', 'DesignPoint', name)
    elif tag == 'Subcatchment' and g is not None and g < ie:
        ie, dep, basis = g, 0.0, 'SUBCATCHMENT_AUTO_REVISE'
        issue('SUBCATCHMENT_IE_REVISED', 'DesignPoint', name, {'native_ie': native, 'final_ie': ie})
    if rim is not None:
        dep = rim - ie
        surface = True
    detail = None
    if dep is not None and dep < 0:
        signature = [name, tag, native, g, rim, dep, control]
        fp = hashlib.sha256(json.dumps(signature, allow_nan=False).encode('utf-8')).hexdigest()
        row = review.get(key(name))
        action = (row.get('ACTION') or '').strip().upper() if row else ''
        action = action.replace(' ', '_')
        if action and row['FINGERPRINT'] != fp:
            raise ValueError(f'{name}: stale negative-depth disposition; regenerate review CSV')
        if action not in ('', 'ACCEPT', 'SET_TO_NULL', 'REVISE'):
            raise ValueError(f'{name}: invalid negative-depth ACTION {action}')
        if action == 'REVISE' and tag in ('Detention Pond', 'Surface Depression'):
            raise ValueError(f'{name}: storage-node IE revision is prohibited')
        detail = {'swmm_node_name': name, 'TAG': tag, 'NATIVE_IE': native,
                  'GROUND': g, 'RIM': rim, 'CALC_DEPTH': dep, 'FINGERPRINT': fp,
                  'ACTION': action, 'COMMENT': (row.get('COMMENT') or '') if row else ''}
        if action == 'SET_TO_NULL':
            dep, surface = None, False
        elif action == 'REVISE':
            if rim is None:
                raise ValueError(f'{name}: no RIM for REVISE')
            ie, dep = rim, 0.0
        elif not action:
            surface = False  # provisional plan only; unresolved review blocks commit
        issue('NEGATIVE_DEPTH_' + (action or 'PENDING'), 'DesignPoint', name, detail)
    plan = {'IE': ie, 'GROUND': g, 'RIM': rim,
            'DEPTH': rounded(dep, 2) if dep is not None else None}
    provenance = {'TAG': tag, 'native_ie': native, 'final_ie': ie, 'basis': basis,
                  'control_link': control, 'surface_applicable': surface}
    return plan, provenance, detail


def write_review(audit, rows, report):
    if not rows:
        return
    p = audit.with_suffix('.negative_depth_review.csv')
    columns = ['swmm_node_name', 'TAG', 'NATIVE_IE', 'GROUND', 'RIM', 'CALC_DEPTH',
               'FINGERPRINT', 'ACTION', 'COMMENT']
    with p.open('x', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    report['negative_depth_review_csv'] = str(p)
    report['unresolved_negative_depths'] = sum(not r['ACTION'] for r in rows)
    print('Negative depth review:', p)
'''


def replace_one(text, old, new, label):
    count = text.count(old)
    if count != 1:
        raise ValueError(f'Unsupported local version: {label} expected once, found {count}. No files changed.')
    return text.replace(old, new, 1)


def patch_engine(s):
    def r(old, new, label):
        nonlocal s
        s = replace_one(s, old, new, label)
    r("VERSION = '0.2'", "VERSION = '0.3.0-rc1'", 'engine version')
    r("def dem_values(a,dem,target_path,points,transform,report):",
      "def dem_values(a,dem,target_path,points,transform,report,report_key='dem'):", 'DEM signature')
    r("report['dem']={'path':str(dem)", "report[report_key]={'path':str(dem)", 'DEM provenance')
    r("result={}; ext=r.extent", "result={}; ext=r.extent; sample_status=Counter()", 'DEM status')
    r("        else: val=None\n        result[k]=val\n        if i%100==0: print(f'  DEM sampled {i}/{len(points)}')\n    return result",
      "        else: val=None\n        sample_status['outside_extent' if not (ext.XMin<=q.X<ext.XMax and ext.YMin<=q.Y<ext.YMax) else 'nodata' if val is None else 'valid']+=1\n        result[k]=val\n        if i%100==0: print(f'  DEM sampled {i}/{len(points)}')\n    report[report_key]['sample_status']=dict(sample_status)\n    return result", 'DEM missingness')
    r("p=str(ref/'DesignPoint')", "p=reference_fc(a,ref,'DesignPoint')", 'reference geometry path')
    r("# Shared model attributes that must agree across scenario sources and the base GDB.",
      "# Static attributes are read ONLY from the authoritative master GDB.", 'master contract')
    r("STATIC_FIELDS[fc]+(RESULT_FIELDS[fc] if results else [])", "(RESULT_FIELDS[fc] if results else STATIC_FIELDS[fc])", 'scenario GDB read')
    start=s.index('def validate_native(base,current,label):')
    end=s.index('def scenario_data(', start)
    s=s[:start]+'''def validate_native(base,current,label):
    # Exact relevant native object inventory by type; no scenario TAG or parameter comparison.
    for fc,records in base.items():
        same_keys(records,current[fc],label+' '+fc)

'''+s[end:]
    r("def scenario_data(a,source,base,parser,report,scenario,seen,inp_geometry):", "def scenario_data(a,source,base,parser,report,scenario,seen):", 'scenario signature')
    start=s.index('        # Compare original INP coordinates and vertices among all file-based scenarios.')
    end=s.index("        meta={'mode':'INP_RPT'",start)
    s=s[:start]+s[end:]
    r("def main(*, hydrology_gdb", HELPERS+"\n\ndef main(*, hydrology_gdb", 'engineering helpers')
    r("         dry_run=True, backup=True):", "         dry_run=True, backup=True, secondary_dem=None, secondary_dem_transformation=None,\n         master_inp=None, review_csv=None, confirm_scenario_compatibility=False):", 'new engine inputs')
    r("        base=read_native(a,s)", "        base=read_native(a,s)\n        if not confirm_scenario_compatibility: raise ValueError('Confirm scenario result provenance and compatibility; automated checks are inventory only')\n        report['scenario_compatibility']='user_confirmed; inventory only, static parameters not compared'\n        if secondary_dem and (elevation_source!='dem' or not a.Exists(str(secondary_dem))): raise ValueError('Secondary DEM requires DEM mode and a valid raster')\n        if ref is not None and (not a.Exists(str(ref)) or ref==h or ref==s): raise ValueError('Reference GDB must be existing and distinct from target and native master')", 'compatibility and fallback checks')
    r("if num(r['INVERTELEV']) is None or not close(r['INVERTELEV'],t['IE'],.0001): raise ValueError(f'{r[\"NAME\"]}: invert mismatch; regenerate geometry')", "if num(r['INVERTELEV']) is None: raise ValueError(f'{r[\"NAME\"]}: invalid master invert')", 'defer IE reconciliation')
    r("['INOFFSET','OUTOFFSET','LENGTH','XSECTION']+", "['INOFFSET','OUTOFFSET','LENGTH','XSECTION','GEOM1','GEOM2','GEOM3','TRANSECT']+", 'master cross section read')
    start=s.index("        if elevation_source=='dem': ground=dem_values(")
    end=s.index('        seen=set(); inp_geometry=[]',start)
    s=s[:start]+'''        ground_sources={k:None for k in points}
        if elevation_source=='dem':
            ground=dem_values(a,dem,p['DesignPoint'],points,dem_transformation,report)
            for k,v in ground.items():
                if v is not None: ground_sources[k]='primary_dem'
            remaining={k:points[k] for k,v in ground.items() if v is None}
            if secondary_dem and remaining:
                fallback=dem_values(a,secondary_dem,p['DesignPoint'],remaining,secondary_dem_transformation,report,'secondary_dem')
                for k,v in fallback.items():
                    if v is not None: ground[k]=v; ground_sources[k]='secondary_dem'
            remaining={k:points[k] for k,v in ground.items() if v is None}
            if ref is not None and remaining:
                fallback=reference_values(a,ref,remaining,reference_xy_tolerance_ft,report,issue)
                for k,v in fallback.items():
                    if v is not None: ground[k]=v; ground_sources[k]='reference'
        elif elevation_source=='reference':
            ground=reference_values(a,ref,points,reference_xy_tolerance_ft,report,issue)
            ground_sources={k:'reference' if v is not None else None for k,v in ground.items()}
        else:
            ground={k:num(r['GROUND']) for k,r in points.items()}
            ground_sources={k:'existing' if v is not None else None for k,v in ground.items()}
        report['ground_sources']={nodes[k]['NAME']:v for k,v in ground_sources.items()}
        report['ground_source_counts']=dict(Counter(v or 'unavailable' for v in ground_sources.values()))
        transects=transect_depths(parser,master_inp,base,report)
        review=read_review(review_csv)
        if review_csv: report['review_input']={'path':str(Path(review_csv).resolve()),'sha256':digest(review_csv)}
        incoming={k:[] for k in nodes}; outgoing={k:[] for k in nodes}
        for r in links.values():
            incoming[key(r['OUTLETNODE'])].append(r); outgoing[key(r['INLETNODE'])].append(r)
        plans={fc:{} for fc in TARGET}; provenance={}; rows=[]; used=set()
        for k,r in nodes.items():
            plan, record, row=node_plan(r,ground[k],outgoing[k],incoming[k],transects,review,issue)
            # Permit native IE or the exact approved final IE (idempotent repeat), not unrelated changes.
            if not (close(points[k]['IE'],r['INVERTELEV'],.0001) or close(points[k]['IE'],plan['IE'],.0001)):
                raise ValueError(f'{r["NAME"]}: target IE is neither native nor current approved GIS IE')
            plans['DesignPoint'][k]=plan; provenance[k]=record
            if row is not None: rows.append(row); used.add(k)
        stale=set(review)-used
        if stale: raise ValueError(f'Review CSV includes nodes no longer in current negative-depth review: {len(stale)}')
        report['node_derivations']={nodes[k]['NAME']:v for k,v in provenance.items()}
        report['ground_coverage']={'available':sum(v is not None for v in ground.values()),'total':len(points)}
        report['unresolved_negative_depths']=0
        write_review(audit,rows,report)
        if not dry_run and report['unresolved_negative_depths']:
            raise ValueError('Complete the negative-depth review CSV and repeat dry run before committing')
'''+s[end:]
    r('        seen=set(); inp_geometry=[]', '        seen=set()', 'scenario geometry state')
    r('report,scenario,seen,inp_geometry)', 'report,scenario,seen)', 'scenario call')
    r('flag,pd,fb=depths(wse,rim)', 'flag,pd,fb=depths(wse,rim) if provenance[k][\'surface_applicable\'] else (None,None,None)', 'surface applicability')
    r("t=target_links[fc][k]; us=key(r['INLETNODE']); ds=key(r['OUTLETNODE'])", "t=target_links[fc][k]; us=key(static_r['INLETNODE']); ds=key(static_r['OUTLETNODE'])", 'master endpoint associations')
    r("item={'US_IE':points[us]['IE'],'DS_IE':points[ds]['IE'],", "item={'US_IE':plans['DesignPoint'][us]['IE'],'DS_IE':plans['DesignPoint'][ds]['IE'],", 'final GIS endpoint inverts')
    r("r['_type']=='Conduit' and r['TAG']!='Dummy' and str(r['XSECTION']).upper()!='DUMMY'", "r['_type']=='Conduit' and static_r['TAG']!='Dummy' and str(static_r['XSECTION']).upper()!='DUMMY'", 'master dummy applicability')
    r("refsub=read(a,ref/'Subcatchment',", "refsub=read(a,reference_fc(a,ref,'Subcatchment'),", 'reference runoff path')
    r("RIM=rounded GROUND for legacy compatibility, not necessarily a physical rim or spillway crest; IS_SURCH is WSE >= RIM, not native SWMM surcharge.", "Classification-specific RIM/DEPTH and approved GIS-only IE exceptions; IS_SURCH is WSE >= RIM for applicable nodes, not native SWMM surcharge.", 'RIM audit warning')
    r("US_IE/DS_IE corrected to node invert; existing SLOPE and raw offset values preserved. Offset alias semantics remain for later review.", "US_IE/DS_IE refer to final GIS node IE; native elevations and hydraulic results unchanged. Existing SLOPE and raw offsets preserved.", 'endpoint audit warning')
    r("Static geometry, full source input equivalence and scenario provenance require independent confirmation. All six scenario fields included; no other fields updated.", "Scenario identity checked by native type and ID; no static parameter or TAG equality check. Compatibility is user-confirmed; original result provenance not independently verified.", 'scenario audit warning')
    r("                report['backup']=str(bp)", "                if not a.Exists(str(bp)): raise RuntimeError('Backup creation could not be verified; no commit attempted')\n                report['backup']=str(bp)", 'backup check')
    return s


def patch_toolbox(s):
    def r(old, new, label):
        nonlocal s
        s = replace_one(s, old, new, label)
    r("label='02A.3 — Populate engineering attributes (all six scenarios) [Testing v0.1.1]'", "label='02A.3 — Populate engineering attributes (all six scenarios) [Testing v0.3.0-rc1]'", 'tool label')
    r("param('elevation','Ground elevation source',choices=['reference','dem','existing'],default='reference',category='Elevations')", "param('elevation','Ground elevation source',choices=['reference','dem','existing'],default='dem',category='Elevations')", 'ground default')
    r("param('dem','Ground elevation DEM','GPRasterLayer',required=False,category='Elevations'),", "param('dem','Primary ground elevation DEM','GPRasterLayer',required=False,category='Elevations'),\n               param('secondary_dem','Secondary DEM (fallback)','GPRasterLayer',required=False,category='Elevations'),\n               param('secondary_transform','Secondary DEM geographic transformation override',required=False,category='Elevations'),\n               file('master_inp','Revised master INP (TRANSECT source; common INP if omitted)',['inp'],required=False,category='Engineering attributes'),\n               flag('confirm_compatibility','Confirm scenario mapping and hydraulic compatibility (inventory checks only)',False,category='Scenario reports'),\n               file('review_csv','Approved negative-depth review CSV (optional)',['csv'],required=False,category='Engineering attributes'),", 'new toolbox parameters')
    r("p['reference'].enabled=elev=='reference' or yes(p,'runoff')", "p['reference'].enabled=elev in ('reference','dem') or yes(p,'runoff')", 'reference fallback visibility')
    r("p['dem'].enabled=elev=='dem'; p['dem_transform'].enabled=elev=='dem'; p['xy'].enabled=elev=='reference'; p['vertical'].enabled=elev!='existing'", "p['dem'].enabled=elev=='dem'; p['dem_transform'].enabled=elev=='dem'; p['secondary_dem'].enabled=elev=='dem'; p['secondary_transform'].enabled=elev=='dem' and bool(val(p,'secondary_dem')); p['xy'].enabled=elev in ('reference','dem'); p['vertical'].enabled=elev!='existing'", 'fallback UI state')
    r("        if not yes(p,'confirm_units'): p['confirm_units'].setErrorMessage('Confirm the actual source units and link-offset convention.')", "        if not yes(p,'confirm_units'): p['confirm_units'].setErrorMessage('Confirm the actual source units and link-offset convention.')\n        if not yes(p,'confirm_compatibility'): p['confirm_compatibility'].setErrorMessage('Confirm scenario mapping and compatibility; only inventory is compared.')", 'provenance UI validation')
    r("elev=val(p,'elevation'); ref=check_gdb(p,'reference') if elev=='reference' or yes(p,'runoff') else None", "elev=val(p,'elevation'); ref=check_gdb(p,'reference') if elev=='reference' or yes(p,'runoff') or (elev=='dem' and val(p,'reference')) else None", 'reference fallback input')
    r("        dem=None\n        if elev=='dem':", "        dem=None; secondary=None\n        if elev=='dem':", 'DEM input')
    r("            dem=arcpy.Describe(val(p,'dem')).catalogPath", "            dem=arcpy.Describe(val(p,'dem')).catalogPath\n            if val(p,'secondary_dem'): secondary=arcpy.Describe(val(p,'secondary_dem')).catalogPath\n        master=check_file(p,'master_inp','.inp') if val(p,'master_inp') else (check_file(p,'common_inp','.inp') if direct and val(p,'common_inp') else None)\n        review=check_file(p,'review_csv','.csv') if val(p,'review_csv') else None", 'secondary DEM and review inputs')
    r("swmm_exporter=str(SCRIPTS['01A']) if direct else None,confirm_cfs_ft=True,elevation_source=elev,dem=dem,", "swmm_exporter=str(SCRIPTS['01A']) if direct or master else None,confirm_cfs_ft=True,elevation_source=elev,dem=dem,\n            secondary_dem=secondary,secondary_dem_transformation=val(p,'secondary_transform') if secondary else None,master_inp=master,review_csv=review,confirm_scenario_compatibility=yes(p,'confirm_compatibility'),", 'new engine arguments')
    r("reference_xy_tolerance_ft=number(p,'xy') if elev=='reference' else 1.0", "reference_xy_tolerance_ft=number(p,'xy') if elev in ('reference','dem') else 1.0", 'fallback XY tolerance')
    # Do not alter execution flags, derived workspace dependency or other tools.
    for literal in ("flag('dry','Dry run — no changes to Hydrology.gdb',True", "flag('backup','Create backup before committing',True", "p['backup'].enabled=not yes(p,'dry')", "dry_run=yes(p,'dry'),backup=yes(p,'backup')"):
        if literal not in s:
            raise ValueError('Unsupported toolbox execution controls; no files changed')
    return s


def file_hash(data):
    return hashlib.sha256(data).hexdigest()


def git_blob(data):
    return hashlib.sha1(f'blob {len(data)}\0'.encode()+data).hexdigest()


def atomic_write(path, data):
    fd, name = tempfile.mkstemp(prefix=path.name+'.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name,path)
    finally:
        if os.path.exists(name): os.unlink(name)


def install(toolbox, check=False):
    toolbox=Path(toolbox).resolve()
    if toolbox.name!='SWMM_GIS_Integration.pyt' or not toolbox.is_file():
        raise ValueError('Select the existing SWMM_GIS_Integration.pyt file')
    root=toolbox.parent; engine=root/ENGINE
    paths=(engine,toolbox); transforms=(patch_engine,patch_toolbox)
    before={p:p.read_bytes() for p in paths}; after={}
    for p,fn,expected in zip(paths,transforms,BASE_BLOBS):
        data=before[p]
        print(p.name, 'pinned baseline blob match:', git_blob(data)==expected)
        source=data.decode('utf-8-sig').replace('\r\n','\n')
        new=fn(source)
        compile(new,str(p),'exec')  # syntax-check only, no ArcPy execution
        after[p]=new.encode('utf-8')
        print('  Old SHA256:',file_hash(data),'\n  New SHA256:',file_hash(after[p]))
    if check:
        print('CHECK PASS: both patched files compile; nothing written.')
        return
    backup=root.parent/(root.name+'_before_02A3_'+datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
    backup.mkdir(exist_ok=False)
    for p in paths:
        dest=backup/p.relative_to(root); dest.parent.mkdir(parents=True,exist_ok=True); shutil.copy2(p,dest)
    if any(p.read_bytes()!=before[p] for p in paths):
        raise RuntimeError('Source changed during installation; no update written')
    written=[]
    try:
        for p in paths:
            atomic_write(p,after[p]); written.append(p)
        if any(p.read_bytes()!=after[p] for p in paths): raise RuntimeError('Installed file readback mismatch')
    except BaseException:
        for p in reversed(written): atomic_write(p,before[p])
        raise
    print('INSTALLED',RELEASE,'\nRollback copies:',backup)
    print('Restart ArcGIS Pro. First use Dry run; commit is enabled after review.')


def self_test():
    import json, math
    from decimal import Decimal, ROUND_HALF_UP
    env={'Path':Path,'hashlib':hashlib,'json':json,'math':math,
         'key':lambda v:v.strip().casefold(),
         'num':lambda v:float(v) if isinstance(v,(int,float)) and math.isfinite(v) else None,
         'rounded':lambda v,n:float(Decimal(str(v)).quantize(Decimal(1).scaleb(-n),rounding=ROUND_HALF_UP))}
    exec(compile(HELPERS,'synthetic_helpers','exec'),env)
    plan=env['node_plan']; notes=[]
    def issue(*args): notes.append(args)
    def node(tag): return {'NAME':'N','TAG':tag,'INVERTELEV':100.0}
    def calc(tag,g,out=(),inc=(),transects=None,review=None):
        return plan(node(tag),g,out,inc,transects or {},review or {},issue)
    weir=lambda n,z:{'NAME':n,'TAG':'Spillway','_type':'Weir','INOFFSET':z}
    pipe={'NAME':'L','TAG':'Storm Drain','_type':'Conduit','XSECTION':'CIRCULAR','GEOM1':3.0}
    irregular=dict(pipe,XSECTION='IRREGULAR',TRANSECT='T')
    assert calc('Storm Manhole',105)[0]=={'IE':100.0,'GROUND':105,'RIM':105,'DEPTH':5.0}
    assert calc('Lift Station',105)[0]['DEPTH']==5
    assert calc('Detention Pond',103,[weir('a',108),weir('b',104)])[0]['RIM']==104
    assert calc('Surface Depression',103,[weir('a',104)])[0]['RIM']==104
    assert calc('OUTFALL',None,inc=[pipe])[0]['RIM']==103
    assert calc('OUTFALL',None,inc=[irregular],transects={'l':4})[0]['RIM']==104
    assert calc('OUTFALL',None,inc=[pipe,irregular])[0]['RIM'] is None
    assert calc('Confluence',99,out=[irregular],transects={'l':4})[0]['DEPTH']==4
    assert calc('Confluence',105)[0]['DEPTH']==5
    assert calc('Subcatchment',99)[0]=={'IE':99,'GROUND':99,'RIM':None,'DEPTH':0.0}
    assert calc('Subcatchment',105)[0]['DEPTH'] is None
    assert calc('Culvert Inlet',105)[0]['RIM'] is None
    negative,prov,row=calc('Storm Manhole',99)
    assert negative['DEPTH']==-1 and not prov['surface_applicable'] and not row['ACTION']
    for action,expected in [('ACCEPT',-1),('SET TO NULL',None),('REVISE',0)]:
        v,p,_=calc('Storm Manhole',99,review={'n':dict(row,ACTION=action)})
        assert v['DEPTH']==expected
        if action=='REVISE': assert v['IE']==99
        if action=='SET TO NULL': assert not p['surface_applicable']
    _,_,storage=calc('Detention Pond',103,[weir('a',99)])
    try: calc('Detention Pond',103,[weir('a',99)],review={'n':dict(storage,ACTION='REVISE')})
    except ValueError: pass
    else: raise AssertionError('Storage revision allowed')
    print('Synthetic node rule tests PASS (17 cases). No ArcPy or live GDB used.')


def main():
    p=argparse.ArgumentParser(description=__doc__,formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--toolbox'); p.add_argument('--check',action='store_true'); p.add_argument('--self-test',action='store_true')
    args=p.parse_args()
    if args.self_test: self_test(); return
    path=args.toolbox
    if not path:
        import tkinter as tk
        from tkinter import filedialog
        root=tk.Tk(); root.withdraw()
        path=filedialog.askopenfilename(title='Select existing SWMM_GIS_Integration.pyt',filetypes=[('Python toolbox','*.pyt')])
        root.destroy()
        if not path: print('Cancelled; no files changed.'); return
    install(path,args.check)


if __name__=='__main__':
    main()
