"""CAD (stock LibreDWG dwgread JSON) and model (stock rvt-rs rvt-schedule CSV) loaders. Native identity (handle,
element id), layer state and xref references are stored as evidence; nothing is inferred about plotted state,
connectors, levels or registration that the stock tool does not expose."""
import csv, json, math, os, subprocess

DWGREAD = '/opt/homebrew/bin/dwgread'


def h(x):
    return '%X' % x[2] if isinstance(x, list) and len(x) >= 3 else ''


def load_dwg(con, source_key, dwg_path, cache_json):
    if not os.path.exists(cache_json):
        subprocess.run([DWGREAD, '-O', 'JSON', '-o', cache_json, dwg_path], check=True, capture_output=True)
    raw = open(cache_json, encoding='utf-8', errors='replace').read()
    try:
        j = json.loads(raw); repaired = False
    except json.JSONDecodeError:
        import re
        # libredwg 0.15 output defects seen on pinned files: empty VBAProject emitted as '{ {} }', trailing commas.
        # Repairs touch decoder JSON only (never the DWG); recorded per source; raises if still unparseable.
        fixed = re.sub(r'"VBAProject": \{\s*\{\s*\}', '"VBAProject": {}', raw)
        fixed = re.sub(r',(\s*[}\]])', r'\1', fixed)
        j = json.loads(fixed); repaired = True
    con.execute('INSERT OR REPLACE INTO meta VALUES(?,?)', ('cad_json_repaired:' + source_key, str(repaired)))
    O = j.get('OBJECTS', [])
    layers = {}
    for o in O:
        if o.get('object') == 'LAYER':
            f = o.get('flag0') or 0
            hd = '%X' % o['handle'][2]
            # libredwg flag0 bit layout (R2000+): 1 frozen, 2 off, 4 frozen-in-new-viewport, 8 locked, 16 plot
            layers[o['handle'][2]] = o.get('name', '')
            con.execute('INSERT OR REPLACE INTO cad_layer VALUES(?,?,?,?,?,?,?,?)', (source_key, hd, o.get('name', ''), f & 1, (f >> 1) & 1, (f >> 3) & 1, (f >> 4) & 1, 1 if '|' in o.get('name', '') else 0))
        elif o.get('object') == 'BLOCK_HEADER':
            xp = o.get('xref_pname') or ''
            con.execute('INSERT OR REPLACE INTO cad_block VALUES(?,?,?,?,?)', (source_key, '%X' % o['handle'][2], o.get('name', ''), xp, 1 if xp else 0))
    n = 0
    for o in O:
        et = o.get('entity')
        if not et: continue
        lay = o.get('layer'); lh = lay[3] if isinstance(lay, list) and len(lay) >= 4 else None
        text = ''; closed = None; npts = None; length = None; bbox = None
        if et == 'TEXT': text = o.get('text_value', '')
        elif et == 'MTEXT': text = o.get('text', '')
        elif et == 'MULTILEADER': text = o.get('ctx.content.txt.default_text', '') or ''
        elif et == 'LWPOLYLINE':
            pts = o.get('points') or []; npts = len(pts); fl = o.get('flag') or 0
            closed = 1 if fl & 512 else 0  # libredwg LWPOLYLINE flag 512 = closed
            if pts and isinstance(pts[0], list):
                length = sum(math.dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1)) + (math.dist(pts[-1], pts[0]) if closed else 0)
                xs = [p[0] for p in pts]; ys = [p[1] for p in pts]; bbox = json.dumps([min(xs), min(ys), max(xs), max(ys)])
        elif et not in ('LINE', 'ARC', 'INSERT', 'HATCH', 'CIRCLE', 'DIMENSION', 'LEADER'):
            continue
        if et == 'INSERT': text = ''
        con.execute('INSERT OR REPLACE INTO cad_entity VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                    (source_key, '%X' % o['handle'][2], et, layers.get(lh, ''), '%X' % lh if lh else '', text, closed, npts, length, bbox, h(o.get('ownerhandle'))))
        n += 1
    hdr = j.get('HEADER', {})
    units = hdr.get('INSUNITS'); meas = hdr.get('MEASUREMENT')
    con.execute('INSERT OR REPLACE INTO meta VALUES(?,?)', ('cad_units:' + source_key, json.dumps({'INSUNITS': units, 'MEASUREMENT': meas, 'LUNITS': hdr.get('LUNITS')})))
    return n


def load_model(con, source_key, issue, csv_path):
    n = 0
    for r in csv.DictReader(open(csv_path, encoding='utf-8-sig')):
        def f(k):
            try: return float(r.get(k) or 'nan')
            except ValueError: return float('nan')
        con.execute('INSERT OR REPLACE INTO model_element VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                    (source_key, issue, r['revit_element_id'], r.get('ifc_type', ''), r.get('name', ''), r.get('level', ''),
                     f('x_ft'), f('y_ft'), f('z_ft'), r.get('host_revit_element_id', ''), r.get('body_source', '')))
        n += 1
    return n
