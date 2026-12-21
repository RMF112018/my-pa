"""Route-independent observation extractors. Input: page segments (text + rectangle in PyMuPDF page space, which
is CropBox-relative, y-down, rotation applied as displayed) from any route (native PyMuPDF lines or OCR lines).
Output: typed observations. Geometry decides structure; no question, value or sheet is special-cased."""
import json, re
from statistics import median
from . import common as C


def band(segs, tol):
    """group segments into horizontal bands by top-y proximity"""
    out = []
    for s in sorted(segs, key=lambda s: (s['y0'], s['x0'])):
        if out and abs(s['y0'] - out[-1][0]['y0']) <= tol:
            out[-1].append(s)
        else:
            out.append([s])
    return [sorted(b, key=lambda s: s['x0']) for b in out]


def hdr_token(t):
    u = t.strip().upper().rstrip(':.')
    return u in C.HEADER_WORDS or u == 'HERTZ'


def find_tables(segs):
    """unit/schedule header rows with >=3 header tokens -> columns -> body bands -> cells"""
    if not segs: return []
    h = median([s['y1'] - s['y0'] for s in segs]) or 6.0
    tables = []
    used = set()
    bands = band(segs, h * 0.35)
    for bi, b in enumerate(bands):
        hs = [s for s in b if hdr_token(s['text'])]
        if len(hs) < 3: continue
        # header tokens must be roughly evenly spaced neighbours (a real column header, not prose)
        hs = sorted(hs, key=lambda s: s['x0'])
        gaps = [hs[i + 1]['x0'] - hs[i]['x1'] for i in range(len(hs) - 1)]
        if max(gaps) > 12 * h: continue
        cols = [{'name': s['text'].strip().upper().rstrip(':.'), 'cx': (s['x0'] + s['x1']) / 2, 'x0': s['x0'], 'x1': s['x1'], 'seg': s} for s in hs]
        pitch = median([cols[i + 1]['cx'] - cols[i]['cx'] for i in range(len(cols) - 1)])
        left = cols[0]['cx'] - pitch * 0.6; right = cols[-1]['cx'] + pitch * 0.6
        rows = []; last_y = b[0]['y1']; misses = 0
        for b2 in bands[bi + 1:]:
            b2 = [s for s in b2 if s['x1'] >= left - 6 * pitch and s['x0'] <= right + pitch]
            if not b2: continue
            if b2[0]['y0'] - last_y > h * 6: break
            if sum(1 for s in b2 if hdr_token(s['text'])) >= 3: break
            cells = []; spans = []; leftsegs = []
            for s in b2:
                cx = (s['x0'] + s['x1']) / 2; w = s['x1'] - s['x0']
                if s['x1'] < left:
                    if s['x1'] >= left - 6 * pitch: leftsegs.append(s)
                    continue
                if cx > right + pitch: continue
                if left <= cx <= right and w <= pitch * 1.6:
                    col = min(cols, key=lambda c: abs(c['cx'] - cx))
                    unitcol = col['name'] in C.UNIT_ALIASES or col['name'] == 'HERTZ'
                    if unitcol and not VALUE_RX.match(s['text'].strip()):
                        spans.append(s); continue
                    cells.append((col, s, abs(col['cx'] - cx) / pitch))
                elif s['x0'] >= left - pitch:
                    spans.append(s)
            if not cells:
                misses += 1
                if misses > (1 if rows else 2): break
                if not spans and not leftsegs: continue
            else:
                misses = 0
            rows.append({'y0': b2[0]['y0'], 'cells': cells, 'spans': spans, 'left': leftsegs})
            last_y = max(s['y1'] for s in b2)
        if rows:
            tables.append({'header': cols, 'pitch': pitch, 'rows': rows, 'bbox': [min(c['x0'] for c in cols) - pitch, b[0]['y0'], right, last_y]})
    return tables


VALUE_RX = re.compile(r'^(?:[\d.,/ ]+(?:\s*[A-Z%"\']{0,4})?|-+|N/?A|TBD|X{2,}|\u2014|\u2013)$', re.I)


def nearest_heading(segs, s, maxdy=260):
    best = None
    for t in segs:
        u = t['text'].strip()
        if t is s or not u.isupper() or len(u) > 70 or not C.HEADING_RX.search(u): continue
        if t['y1'] <= s['y0'] + 1 and s['y0'] - t['y1'] <= maxdy and t['x0'] - 700 <= s['x0'] <= t['x1'] + 700:
            if best is None or t['y1'] > best['y1']: best = t
    return best


def page_observations(segs, page_ctx):
    """page_ctx: dict(source_key, page_index, sheet_id, issue, discipline, route). returns list of observation dicts"""
    obs = []
    base = {k: page_ctx[k] for k in ('source_key', 'page_index', 'sheet_id', 'issue', 'discipline', 'route')}

    def add(kind, segs_, subject='', attribute='', value_raw='', unit_raw='', heading='', context='', basis='', flags=()):
        xs0 = min(s['x0'] for s in segs_); ys0 = min(s['y0'] for s in segs_); xs1 = max(s['x1'] for s in segs_); ys1 = max(s['y1'] for s in segs_)
        vn = C.norm_number(value_raw) if re.fullmatch(r'[\d,]+(\.\d+)?', value_raw.strip()) else C.norm_key(value_raw)
        fl = list(flags)
        if C.PLACEHOLDER_RX.search(value_raw or ''): fl.append('placeholder_or_tbd')
        o = dict(base, kind=kind, subject=C.norm_text(subject), attribute=C.norm_text(attribute), value_raw=value_raw,
                 value_norm=vn, unit_raw=unit_raw, unit_norm=C.norm_unit(unit_raw) if unit_raw else '', heading=C.norm_text(heading),
                 x0=xs0, y0=ys0, x1=xs1, y1=ys1, seg_ids=json.dumps([s.get('seg_id') for s in segs_]), context=C.norm_text(context)[:400],
                 confidence_basis=basis, flags=','.join(sorted(set(fl))))
        obs.append(o)
        return o

    # headings
    for s in segs:
        u = s['text'].strip()
        if u.isupper() and 4 <= len(u) <= 70 and C.HEADING_RX.search(u):
            add('heading', [s], value_raw=u, basis='uppercase heading vocabulary')
    # tables (cells bound to header column and to the row label)
    tabled = set()
    for ti, t in enumerate(find_tables(segs)):
        head = nearest_heading(segs, t['header'][0]['seg'])
        htxt = head['text'] if head else ''
        cur_subject = ''
        for r in t['rows']:
            labels = [s for s in r['left'] if not s['text'].strip().upper().rstrip(':').split(':')[0] in C.LABEL_WORDS]
            if labels:
                cur_subject = labels[0]['text']
            subj = labels[0]['text'] if labels else ''
            for col, s, off in r['cells']:
                tabled.add(id(s))
                fl = []
                if not subj: fl.append('row_label_missing')
                if off > 0.35: fl.append('column_offset_%.2f' % off)
                add('table_cell', [col['seg'], s] + (labels[:1] or []), subject=subj, attribute=col['name'], value_raw=s['text'].strip(),
                    unit_raw=col['name'] if col['name'] in C.UNIT_ALIASES or col['name'] == 'HERTZ' else '', heading=htxt,
                    context='row=' + ' | '.join(x['text'] for x in r['left'] + [c[1] for c in r['cells']]),
                    basis='header column x-centre match (offset %.2f pitch) + same-band row label' % off, flags=fl)
            for s in r['spans']:
                tabled.add(id(s))
    # key-value (inline "KEY: value" or label segment + right neighbour in same band); subject = nearest row label above-left
    h = median([s['y1'] - s['y0'] for s in segs]) if segs else 6
    bands = band(segs, h * 0.35)
    lefts = []
    for b in bands:
        for s in b:
            key = s['text'].strip().upper().rstrip(':')
            m = re.match(r'^([A-Z][A-Z /&.]{1,28}):\s*(.+)$', s['text'].strip())
            head = None
            if m and m.group(1).strip() in C.LABEL_WORDS:
                head = nearest_heading(segs, s)
                subj = _subject_for(segs, s, h)
                add('key_value', [s], subject=subj, attribute=m.group(1).strip(), value_raw=m.group(2).strip(),
                    heading=head['text'] if head else '', context=s['text'], basis='inline KEY: value')
            elif key in C.LABEL_WORDS:
                right = [t for t in b if t is not s and t['x0'] > s['x1'] and t['x0'] - s['x1'] < 30 * h / 6.6 * 1.0 + 60]
                if right:
                    r0 = right[0]
                    head = nearest_heading(segs, s)
                    add('key_value', [s, r0], subject=_subject_for(segs, s, h), attribute=key, value_raw=r0['text'].strip(),
                        heading=head['text'] if head else '', context=s['text'] + ' ' + r0['text'], basis='label + right neighbour same band')
    # quantities in free text (notes); skip segments already captured as table cells
    for s in segs:
        if id(s) in tabled: continue
        for m in C.QTY_RX.finditer(s['text']):
            head = nearest_heading(segs, s)
            add('quantity', [s], subject='', attribute=m.group(2).upper(), value_raw=m.group(1), unit_raw=m.group(2),
                heading=head['text'] if head else '', context=s['text'], basis='number+unit regex in note text')
    # codes (finish/equipment marks); definition when more text follows on the same band
    for b in bands:
        for i, s in enumerate(b):
            for m in C.CODE_RX.finditer(s['text']):
                code = m.group(1)
                rest = s['text'][m.end():].strip(' :-')
                nb = []
                for t in b[i + 1:]:
                    if t['x0'] - (nb[-1]['x1'] if nb else s['x1']) > 400 or len(nb) >= 6: break
                    if C.has_pii(t['text']): break
                    nb.append(t)
                tail = ' '.join(t['text'] for t in nb)
                desc = (rest + ' ' + tail).strip()
                lead = re.sub(r'^(?:[/,&+ ]*[A-Z]{1,4}-\d{1,3}[A-Z]?)+[/,&+ ]*', '', desc)
                head = nearest_heading(segs, s, maxdy=600)
                is_def = bool(re.search(r'[A-Za-z]{3,}', lead)) and (not any(t is not s and 0 <= s['x0'] - t['x1'] < 150 for t in b) or not rest) and len(nb) >= 1
                kind = 'code_definition' if is_def else 'code_mention'
                add(kind, [s] + nb if kind == 'code_definition' else [s], subject=code, attribute='definition' if kind == 'code_definition' else 'mention',
                    value_raw=desc[:300] if kind == 'code_definition' else '', heading=head['text'] if head else '', context=s['text'] + ' ' + tail,
                    basis='code leads its band; following same-band text (<=6 segments, gap<=400pt, stops at contact data)' if kind == 'code_definition' else 'code pattern')
    # room tags: a 3-digit number segment with an uppercase name segment directly above/below
    for s in segs:
        t = s['text'].strip()
        if re.fullmatch(r'\d{3}[A-Z]?', t):
            near = [u for u in segs if u is not s and abs((u['x0'] + u['x1']) / 2 - (s['x0'] + s['x1']) / 2) < 40
                    and 0 < abs(u['y0'] - s['y0']) < 3 * h and re.fullmatch(r"[A-Z][A-Z .'/&-]{2,30}", u['text'].strip())]
            if near:
                add('room_tag', [s, near[0]], subject=t, attribute='room_name', value_raw=near[0]['text'].strip(), context=s['text'] + ' / ' + near[0]['text'],
                    basis='3-digit tag + adjacent uppercase name')
    return obs


def _subject_for(segs, s, h):
    """row-label semantics: among nearby segments at or above s and not to its right, take the leftmost column,
    then the nearest one at/above s that is not a label word, not numeric and not long prose"""
    cand = []
    for t in segs:
        u = t['text'].strip()
        if t is s or t['x0'] > s['x0'] + 1 or t['y0'] > s['y0'] + 1 or s['y0'] - t['y0'] > 12 * h or s['x0'] - t['x0'] > 400: continue
        if u.upper().rstrip(':').split(':')[0] in C.LABEL_WORDS or len(u) > 40 or not re.search(r'[A-Z]{2}', u) or ':' in u: continue
        cand.append(t)
    if not cand: return ''
    xmin = min(t['x0'] for t in cand)
    col = [t for t in cand if t['x0'] - xmin < 3]
    return max(col, key=lambda t: t['y0'])['text'].strip()


def sheet_identity(segs, W, H, page_label):
    """title-block sheet id: SHEET_RX tokens in the right 18%/lower 55%, choose largest text height"""
    cand = [s for s in segs if s['x0'] > W * 0.82 and s['y0'] > H * 0.45 and C.SHEET_RX.match(s['text'].strip())]
    if cand:
        best = max(cand, key=lambda s: (s['y1'] - s['y0'], s['y0']))
        ids = sorted({c['text'].strip() for c in cand})
        title = ''
        above = [s for s in segs if s['x0'] > W * 0.82 and 0 < best['y0'] - s['y1'] < 40 and s['text'].isupper()]
        if above: title = max(above, key=lambda s: s['y1'])['text']
        basis = 'title-block text (largest of %d candidates: %s)' % (len(cand), ';'.join(ids[:4]))
        return best['text'].strip(), basis, title
    if page_label:
        return page_label.strip(), 'page label only (no title-block match)', ''
    return '', 'UNBOUND: no title-block id and no page label', ''
