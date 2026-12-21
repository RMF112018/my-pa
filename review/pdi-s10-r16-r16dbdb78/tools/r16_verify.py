"""R16 (D03) evidence-support verifier: does the cited location in the pinned local source actually carry the claimed
value, for the claimed subject and attribute, in the claimed issue?

Status: VERIFIED | CONTRADICTED (the located cell/rectangle/entity/count says something else, or the witness is empty or
missing) | INSUFFICIENT (value present but its subject/attribute/unit binding cannot be established) | UNVERIFIED (no
derivative, local file or locator to check against). Only VERIFIED counts as support.

Rules (R15 accepted page hits and normalised away decimals; both are gone):
- tokens are compared exactly: sign, decimal point, digit grouping, fraction slash, letters vs digits ('I50' != '150');
  only sentence punctuation after an alphabetic token ('GMP.') is dropped.
- the value must lie inside the cited rectangle (2 pt pad); a page-level hit is never support.
- table cells: the subject's row (inside the rectangle's band) x the attribute header's column (nearest header above);
  the cell must equal the value. Unit must be the header or appear in the cell.
- labelled values: the subject must be on the value's row, inside the rectangle, or the label of a stacked block above.
- OCR rows: only the cited route's derivative (engine and dpi) is read; detections inside the rectangle must equal the
  value and the subject must be detected on the same row.
- the claimed issue must be an active membership of the cited source.
- CAD: an empty or unparsable derivative supports nothing; CADQ fence-polyline counts are recomputed; handles must exist
  with the stated entity type and layer.
- model: the element must exist in the cited source's own export with the stated type and name; an empty export is no
  witness for 'SET'."""
import collections, csv, json, os, re, sqlite3

STATUSES = ('VERIFIED', 'CONTRADICTED', 'INSUFFICIENT', 'UNVERIFIED')


def ntok(t):
    t = (t or '').strip().upper()
    if re.fullmatch(r'[A-Z][A-Z/&-]*[.,:;]', t):
        t = t[:-1]
    return t


def toks(s):
    return [x for x in (ntok(w) for w in re.split(r'\s+', s or '')) if x]


def contiguous(needle, hay):
    n = len(needle)
    return n > 0 and any(hay[i:i + n] == needle for i in range(len(hay) - n + 1))


def inside(w, r, pad=2.0):
    return w[0] >= r[0] - pad and w[1] >= r[1] - pad and w[2] <= r[2] + pad and w[3] <= r[3] + pad


def rows_of(ws, tol=2.5):
    rows = []
    for w in sorted(ws, key=lambda w: ((w[1] + w[3]) / 2, w[0])):
        cy = (w[1] + w[3]) / 2
        if rows and abs(rows[-1][0] - cy) <= tol:
            rows[-1][1].append(w)
        else:
            rows.append([cy, [w]])
    return [(cy, sorted(r, key=lambda w: w[0])) for cy, r in rows]


def load_cad(path):
    raw = open(path, encoding='utf-8', errors='replace').read()
    try:
        j = json.loads(raw)
    except ValueError:
        raw = re.sub(r'"VBAProject": \{\s*\{\s*\}', '"VBAProject": {}', raw)
        raw = re.sub(r',(\s*[}\]])', r'\1', raw)
        try:
            j = json.loads(raw)
        except ValueError:
            return None
    objs = j.get('OBJECTS') if isinstance(j, dict) else None
    if not objs:
        return None
    by, layers = {}, {}
    for o in objs:
        h = o.get('handle')
        if isinstance(h, list) and len(h) >= 3:
            by['%X' % h[2]] = o
            if o.get('object') == 'LAYER':
                layers[h[2]] = o.get('name', '')
    return by, layers, objs


def layer_name(o, layers):
    lay = o.get('layer')
    return layers.get(lay[3]) if isinstance(lay, list) and len(lay) >= 4 else None


class Verifier:
    def __init__(self, db, ocr, cad, model):
        import pymupdf
        self.pm = pymupdf
        self.con = sqlite3.connect('file:%s?mode=ro' % db, uri=True) if os.path.exists(db) else sqlite3.connect(db)
        self.docs = {}; self.cad = cad; self.model = model; self.cadcache = {}; self.mdlcache = {}; self.ojs = {}
        self.ocr = collections.defaultdict(list)
        if ocr and os.path.exists(os.path.join(ocr, 'index.csv')):
            for r in csv.DictReader(open(os.path.join(ocr, 'index.csv'))):
                self.ocr[(r['source_key'], int(r['page_index']))].append(os.path.join(ocr, r['file']))

    # ---------------------------------------------------------------- helpers
    def issues_of(self, sk):
        try:
            m = {r[0] for r in self.con.execute('SELECT issue FROM membership WHERE source_key=? AND active=1', (sk,))}
        except sqlite3.Error:
            m = set()
        if not m:
            r = self.con.execute('SELECT issue FROM source WHERE source_key=?', (sk,)).fetchone()
            m = {r[0]} if r else set()
        return m

    def words(self, sk, pi):
        if sk not in self.docs:
            r = self.con.execute('SELECT local_path FROM source_locator WHERE source_key=?', (sk,)).fetchone()
            if not r or not os.path.exists(r[0]):
                return 'nofile'
            self.docs[sk] = self.pm.open(r[0])
        d = self.docs[sk]
        if pi < 0 or pi >= d.page_count:
            return None
        return d[pi].get_text('words')

    def res(self, status, reason, **checks):
        return {'status': status, 'reason': reason, 'checks': checks}

    # ---------------------------------------------------------------- entry
    def verify(self, e):
        oid, sk = e.get('obs_id', ''), e.get('source_key', '')
        try:
            if e.get('issue') and e['issue'] not in self.issues_of(sk):
                return self.res('CONTRADICTED', 'claimed issue is not an active membership of the cited source', issue_ok=False)
            if oid.startswith('MDL-'):
                return self.model_row(e)
            if oid.startswith('CADQ-'):
                return self.cadq(e)
            if oid.startswith('CAD-'):
                return self.cad_row(e)
            if oid.startswith('SEG-'):
                r = self.con.execute('SELECT source_key FROM segment WHERE seg_id=?', (int(oid[4:]),)).fetchone()
                if r and r[0] != sk:
                    return self.res('CONTRADICTED', 'segment belongs to another source', seg_source_ok=False)
            if (e.get('route') or 'native') == 'native':
                return self.native(e)
            return self.ocr_row(e)
        except Exception as x:  # never a silent pass
            return self.res('UNVERIFIED', 'verifier error %s' % type(x).__name__)

    # ---------------------------------------------------------------- model / CAD
    def model_row(self, e):
        sk = e['source_key']
        r = self.con.execute('SELECT sha256 FROM source WHERE source_key=?', (sk,)).fetchone()
        if not r:
            return self.res('UNVERIFIED', 'source unknown')
        f = os.path.join(self.model or '/nonexistent', r[0][:8] + '.elements.csv')
        if not os.path.exists(f):
            return self.res('UNVERIFIED', 'no model export for the cited source')
        if sk not in self.mdlcache:
            self.mdlcache[sk] = {x['revit_element_id']: x for x in csv.DictReader(open(f, encoding='utf-8-sig'))}
        rows = self.mdlcache[sk]; sub = e.get('subject')
        if sub == 'SET':
            return self.res('VERIFIED' if rows else 'CONTRADICTED', 'export present with %d elements' % len(rows), elements=len(rows))
        if sub in ('UNLEVELLED', 'elements without level'):
            n = sum(1 for x in rows.values() if not (x.get('level') or '').strip())
            return self.res('VERIFIED' if n else 'CONTRADICTED', '%d elements without level' % n)
        x = rows.get(sub)
        if x is None:
            return self.res('CONTRADICTED', 'element not in the cited source export', element_found=False)
        name, val = x.get('name') or '', e.get('value_raw') or ''
        name_ok = (not val) or name == val or (len(val) >= 20 and name.startswith(val))
        type_ok = (not e.get('attribute')) or (x.get('ifc_type') or '') == e['attribute']
        return self.res('VERIFIED' if name_ok and type_ok else 'CONTRADICTED', 'model element fields', name_ok=name_ok, type_ok=type_ok)

    def cadobj(self, sk):
        if sk not in self.cadcache:
            f = os.path.join(self.cad or '/nonexistent', sk + '.json')
            self.cadcache[sk] = load_cad(f) if os.path.exists(f) else 'missing'
        return self.cadcache[sk]

    def cadq(self, e):
        c = self.cadobj(e['source_key'])
        if c == 'missing':
            return self.res('UNVERIFIED', 'no CAD derivative')
        if c is None:
            return self.res('CONTRADICTED', 'CAD derivative empty or unparsable: no count can be supported')
        by, layers, objs = c
        n = sum(1 for o in objs if o.get('entity') == 'LWPOLYLINE' and 'FENC' in (layer_name(o, layers) or '').upper())
        ok = str(n) == str(e.get('value_raw')).strip()
        return self.res('VERIFIED' if ok else 'CONTRADICTED', 'recomputed fence-layer LWPOLYLINE count %d' % n, recomputed=n)

    def cad_row(self, e):
        c = self.cadobj(e['source_key'])
        if c == 'missing':
            return self.res('UNVERIFIED', 'no CAD derivative')
        if c is None:
            return self.res('CONTRADICTED', 'CAD derivative empty or unparsable')
        by, layers, _ = c
        h = e['obs_id'].split('-', 2)[2].upper()
        o = by.get(h)
        if o is None:
            return self.res('CONTRADICTED', 'handle not in derivative', handle_found=False)
        et = o.get('entity') or o.get('object') or ''
        sub = (e.get('subject') or '').split()
        ch = {'handle_found': True}
        if len(sub) == 2:  # 'ETYPE HANDLE'
            ch['etype_ok'] = sub[0].upper() == et.upper() and sub[1].upper() == h
        elif len(sub) == 1 and sub[0].upper() == h:  # register form: subject = handle, attribute = entity type
            ch['etype_ok'] = (e.get('attribute') or '').upper() == et.upper()
        att, val = (e.get('attribute') or '').lower(), e.get('value_raw') or ''
        if att == 'layer':
            ch['layer_ok'] = (layer_name(o, layers) or '') == val
        elif val and not val.startswith('[CAD text withheld'):
            txt = o.get('text_value') or o.get('text') or ''
            ch['text_ok'] = val in txt
        ok = all(v for v in ch.values())
        return self.res('VERIFIED' if ok else 'CONTRADICTED', 'cad entity fields', **ch)

    # ---------------------------------------------------------------- PDF native
    def native(self, e):
        sk, pi, r = e['source_key'], int(e.get('physical_page') or 0) - 1, e.get('rect_pt') or [0, 0, 0, 0]
        if pi < 0:
            return self.res('UNVERIFIED', 'no page locator')
        ws = self.words(sk, pi)
        if ws == 'nofile':
            return self.res('UNVERIFIED', 'local source unavailable')
        if ws is None:
            return self.res('CONTRADICTED', 'cited page does not exist', page_exists=False)
        ch = {'page_exists': True}
        sid = e.get('sheet_id') or ''
        if sid and not sid.startswith('['):
            ch['sheet_on_page'] = any(ntok(w[4]) == ntok(sid) for w in ws)
            if not ch['sheet_on_page']:
                return self.res('CONTRADICTED', 'sheet id not on the cited page', **ch)
        val = toks(e.get('value_raw'))
        if not val:
            return self.res('INSUFFICIENT', 'empty value', **ch)
        kind = e.get('kind') or ''
        if kind == 'table_cell':
            return self.table_cell(e, ws, r, val, ch)
        inr = [w for w in sorted(ws, key=lambda w: (round((w[1] + w[3]) / 2), w[0])) if inside(w, r)]
        ch['value_in_rect'] = contiguous(val, [ntok(w[4]) for w in inr])
        if not ch['value_in_rect']:
            return self.res('CONTRADICTED' if inr else 'INSUFFICIENT', 'value not inside the cited rectangle', **ch)
        unit = ntok(e.get('unit_raw') or '')
        if unit:
            ch['unit_bound'] = unit in [ntok(w[4]) for w in inr] or unit == ntok((e.get('attribute') or '').split(' {')[0])
            if not ch['unit_bound']:
                return self.res('INSUFFICIENT', 'unit not bound to the value', **ch)
        sub = toks(e.get('subject'))
        if kind in ('key_value', 'code_definition', 'schedule_row_code', 'table_row') and sub:
            vw = [w for w in inr if ntok(w[4]) in val]
            y0, y1 = min(w[1] for w in vw), max(w[3] for w in vw)
            rowt = [ntok(w[4]) for w in sorted(ws, key=lambda w: w[0]) if y0 - 2 <= (w[1] + w[3]) / 2 <= y1 + 2]
            ch['subject_bound'] = contiguous(sub, rowt) or contiguous(sub, [ntok(w[4]) for w in inr]) or self.block_bound(ws, r, sub)
            if not ch['subject_bound']:
                return self.res('INSUFFICIENT', 'subject not bound to the value', **ch)
        if kind == 'room_tag' and sub:
            near = [ntok(w[4]) for w in ws if r[0] - 80 <= w[0] <= r[2] + 80 and r[1] - 40 <= w[1] <= r[3] + 40]
            ch['room_number_near'] = contiguous(sub, near)
            if not ch['room_number_near']:
                return self.res('INSUFFICIENT', 'room number not near the room name', **ch)
        return self.res('VERIFIED', 'value inside the cited rectangle with its binding', **ch)

    def block_bound(self, ws, r, sub):
        R = rows_of(ws)
        me = [i for i, (cy, row) in enumerate(R) if r[1] - 1 <= cy <= r[3] + 1]
        if not me:
            return False
        i = me[0]
        for j in range(i - 1, max(-1, i - 4), -1):
            cy, row = R[j]
            if not any(abs(w[0] - r[0]) <= 4 for w in row):
                continue
            if R[i][0] - cy > 48:
                return False
            rt = [ntok(w[4]) for w in row if w[0] >= r[0] - 4]
            return contiguous(sub, rt[:len(sub)])
        return False

    def table_cell(self, e, ws, r, val, ch):
        sub = toks(e.get('subject')); att = toks((e.get('attribute') or '').split(' {')[0])
        R = rows_of(ws)
        srow = None
        for cy, row in R:
            if r[1] - 3 <= cy <= r[3] + 3 and contiguous(sub, [ntok(w[4]) for w in row]):
                srow = (cy, row)
        ch['subject_row'] = srow is not None
        if not srow:
            return self.res('INSUFFICIENT', 'subject row not inside the cited rectangle band', **ch)
        hdr = None
        for cy, row in R:
            if srow[0] - 120 <= cy < srow[0] - 2:
                for w in row:
                    if att and ntok(w[4]) == att[0] and r[0] - 40 <= (w[0] + w[2]) / 2 <= r[2] + 40:
                        if hdr is None or cy > hdr[1]:
                            hdr = (w, cy)
        ch['attribute_header'] = hdr is not None
        if not hdr:
            return self.res('INSUFFICIENT', 'attribute header not found above the subject row within the rectangle columns', **ch)
        hx0, hx1 = hdr[0][0], hdr[0][2]
        cell = [w for w in srow[1] if hx0 - 8 <= (w[0] + w[2]) / 2 <= hx1 + 8]
        ct = [ntok(w[4]) for w in cell]
        ch['cell_equals_value'] = ct == val or contiguous(val, ct)
        if not cell:
            return self.res('INSUFFICIENT', 'cell empty', **ch)
        if not ch['cell_equals_value']:
            return self.res('CONTRADICTED', 'the cell at subject row x attribute column holds a different value', **ch)
        ch['cell_inside_rect'] = all(inside(w, r) for w in cell)
        unit = ntok(e.get('unit_raw') or '')
        ch['unit_bound'] = (not unit) or unit == att[0] or unit in ct
        if not (ch['cell_inside_rect'] and ch['unit_bound']):
            return self.res('INSUFFICIENT', 'cell found but rectangle or unit binding incomplete', **ch)
        return self.res('VERIFIED', 'cell value equals the claimed value', **ch)

    # ---------------------------------------------------------------- OCR derivative
    def ocr_row(self, e):
        sk, pi, r = e['source_key'], int(e.get('physical_page') or 0) - 1, e.get('rect_pt') or [0, 0, 0, 0]
        m = re.fullmatch(r'([a-z]+)_(\d+)', e.get('route') or '')
        if not m or pi < 0:
            return self.res('UNVERIFIED', 'route or page locator not checkable')
        eng, dpi = m.group(1), int(m.group(2))
        files = []
        for f in self.ocr.get((sk, pi), []):
            if f not in self.ojs:
                self.ojs[f] = json.load(open(f))
            js = self.ojs[f]
            if js.get('engine') == eng and int(js.get('dpi', 0)) == dpi:
                files.append(js)
        if not files:
            return self.res('UNVERIFIED', 'no derivative for the cited route')
        val = toks(e.get('value_raw')); sub = toks(e.get('subject'))
        best = None
        for js in files:
            k = js['dpi'] / 72.0
            R = [v * k for v in r]
            dets = js.get('detections') or []
            ins = sorted([d for d in dets if inside(d['box_px'], R, 6)], key=lambda d: (d['box_px'][1], d['box_px'][0]))
            it = [t for d in ins for t in toks(d['text'])]
            ok_v = contiguous(val, it)
            ok_s = True
            if ok_v and sub:
                y0, y1 = R[1], R[3]
                rowt = [t for d in sorted(dets, key=lambda d: d['box_px'][0]) if y0 - 6 <= (d['box_px'][1] + d['box_px'][3]) / 2 <= y1 + 6 for t in toks(d['text'])]
                ok_s = contiguous(sub, rowt) or contiguous(sub, it)
            st = 'VERIFIED' if ok_v and ok_s else ('INSUFFICIENT' if ok_v else ('CONTRADICTED' if ins else 'INSUFFICIENT'))
            if best is None or st == 'VERIFIED':
                best = self.res(st, 'route derivative detections inside the rectangle', value_in_rect=ok_v, subject_on_row=ok_s, engine=eng, dpi=dpi)
            if st == 'VERIFIED':
                break
        return best
